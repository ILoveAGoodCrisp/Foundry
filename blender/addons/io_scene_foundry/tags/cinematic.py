"""Native cinematic camera and event records, detached from their tag handles."""
from collections import Counter, defaultdict, deque
from functools import partial
from hashlib import blake2s
import json
from math import atan, degrees, isfinite, radians, tan
from struct import pack, unpack
from types import SimpleNamespace
from uuid import uuid4
from .backend import TagDocument
from .blender import BlenderTag
from .cinematic_script import encode_script_data
from .cinematic_weapon import read_cinematic_player_weapon_clone
from ..exceptions import ExportCancelled
from ..game.camera_fov import final_hfov_from_tag_focal, tag_focal_from_final_hfov


def cinematic_tag_lens(blender_lens: float, blender_gate: float, film_aperture: float,
                       render_aspect: float, *, game: str = 'halo3') -> float:
    """Encode H3/ODST's final horizontal view using Blender's resolved gate.

render_aspect is retained for callers; view_frame already resolves its effect
on sensor fit into blender_gate. The cinematic inverse uses the 4:3 reference.
"""
    if not all(isfinite(v) and v > 0 for v in (blender_lens, blender_gate, film_aperture, render_aspect)):
        raise ValueError('Cinematic lens, film aperture and render aspect must be positive')
    return tag_focal_from_final_hfov(2 * atan(blender_gate / (2 * blender_lens)), film_aperture)


def cinematic_blender_lens(tag_lens: float, blender_gate: float, film_aperture: float,
                           render_aspect: float, *, game: str = 'halo3') -> float:
    """Reconstruct the rendered main-camera lens, including animated focal lengths."""
    if not isfinite(tag_lens) or not all(isfinite(v) and v > 0 for v in (blender_gate, film_aperture, render_aspect)):
        raise ValueError('Cinematic lens, film aperture and render aspect must be positive')
    hfov = final_hfov_from_tag_focal(tag_lens, film_aperture)
    return blender_gate / (2 * tan(hfov / 2))


class CinematicCameraDocument(TagDocument):
    REACH_DOF_FIELDS = ('depth of field', 'near focal plane distance', 'far focal plane distance',
                        'focal depth', 'blur amount')
    EXTRA_DOF_BASELINE = 'foundry_cinematic_extra_camera_dof'
    EXTRA_DOF_DESTINATIONS = 'foundry_cinematic_extra_camera_dof_exports'
    ACTOR_PRELOAD_BASELINE = 'foundry_cinematic_actor_preload_textures'
    ACTOR_PRELOAD_DESTINATIONS = 'foundry_cinematic_actor_preload_exports'
    ACTOR_HIGH_RES_BASELINE = 'foundry_cinematic_actor_high_res'
    ACTOR_HIGH_RES_DESTINATIONS = 'foundry_cinematic_actor_high_res_exports'
    SHOT_EFFECTS = {'Atmosphere Fog': 'atmosphere_fog', 'Camera Effects': 'camera_effects', 'Cubemap': 'cubemap'}
    SHOT_EFFECT_BASELINE = 'foundry_cinematic_shot_effects'
    SHOT_EFFECT_ORIGIN = 'foundry_cinematic_shot_origin'
    SHOT_EFFECT_LAYOUT = 'foundry_cinematic_shot_layout'
    SHOT_SCRIPT_BASELINE = 'foundry_cinematic_shot_scripts'
    SHOT_SCRIPT_DESTINATIONS = 'foundry_cinematic_shot_script_exports'
    SHOT_CONTROL_BASELINE = 'foundry_cinematic_shot_controls'
    SHOT_CONTROL_DESTINATIONS = 'foundry_cinematic_shot_control_exports'
    SHOT_CONTROL_SCALARS = {'environment darken': 'environment_darken', 'forced exposure': 'forced_exposure'}
    SHOT_CONTROL_FLAGS = {
        'Instant Auto-Exposure': 'instant_auto_exposure',
        'Force Exposure': 'force_exposure',
        'Generate Looping Script': 'generate_looping_script',
    }
    CAMERA_EVENT_BASELINE = 'foundry_cinematic_camera_events'
    CAMERA_EVENT_DESTINATIONS = 'foundry_cinematic_camera_event_exports'
    SCREEN_EFFECT_BASELINE = 'foundry_cinematic_screen_effects'
    SCREEN_EFFECT_DESTINATIONS = 'foundry_cinematic_screen_effect_exports'
    INPUT_CONSTRAINT_BASELINE = 'foundry_cinematic_input_constraints'
    INPUT_CONSTRAINT_DESTINATIONS = 'foundry_cinematic_input_constraint_exports'
    TEXTURE_MOVIE_BASELINE = 'foundry_cinematic_texture_movies'
    TEXTURE_MOVIE_DESTINATIONS = 'foundry_cinematic_texture_movie_exports'
    TEXTURE_MOVIE_STOP_FLAG = 'Stop Movie At Frame (rather than starting it)'
    CLIP_PLANE_BASELINE = 'foundry_cinematic_clip_planes'
    CLIP_PLANE_DESTINATIONS = 'foundry_cinematic_clip_plane_exports'
    AUTO_CLIP_DESTINATIONS = 'foundry_cinematic_auto_clip_exports'
    CAMERA_EVENT_LIST_STORAGE = {
        'screen effects': (SCREEN_EFFECT_BASELINE, SCREEN_EFFECT_DESTINATIONS),
        'user input constraints': (INPUT_CONSTRAINT_BASELINE, INPUT_CONSTRAINT_DESTINATIONS),
        'texture movies': (TEXTURE_MOVIE_BASELINE, TEXTURE_MOVIE_DESTINATIONS),
        'clip': (CLIP_PLANE_BASELINE, CLIP_PLANE_DESTINATIONS),
    }
    EFFECT_SCALE_BASELINE = 'foundry_cinematic_effect_scale'
    EFFECT_SCALE_DESTINATIONS = 'foundry_cinematic_effect_scale_exports'
    FOLEY_BASELINE = 'foundry_cinematic_foley'
    FOLEY_DESTINATIONS = 'foundry_cinematic_foley_exports'
    FOLEY_EVENT_ID = 'foundry_cinematic_foley_cue'
    FOLEY_STOP_FLAG = 'Stop Music At Frame (rather than starting it)'
    TIMED_SCRIPT_BASELINE = 'foundry_cinematic_timed_scripts'
    TIMED_SCRIPT_DESTINATIONS = 'foundry_cinematic_timed_script_exports'
    TIMED_SCRIPT_EVENT_ID = 'foundry_cinematic_timed_script_cue'
    TIMED_EFFECT_BASELINE = 'foundry_cinematic_timed_effects'
    TIMED_EFFECT_DESTINATIONS = 'foundry_cinematic_timed_effect_exports'
    TIMED_EFFECT_EVENT_ID = 'foundry_cinematic_timed_effect_cue'
    DIALOGUE_BASELINE = 'foundry_cinematic_dialogue'
    DIALOGUE_DESTINATIONS = 'foundry_cinematic_dialogue_exports'
    DIALOGUE_EVENT_ID = 'foundry_cinematic_dialogue_cue'
    FUNCTION_BASELINE = 'foundry_cinematic_function_keys'
    FUNCTION_DESTINATIONS = 'foundry_cinematic_function_key_exports'
    FUNCTION_EVENT_ID = 'foundry_cinematic_function_key'
    FUNCTION_CLEAR_FLAG = 'clear function (Value and Interpolation time are unused)'
    DIALOGUE_VALUES = {
        'scale': 'scale', 'lipsync actor': 'actor', 'default sound effect': 'default_sound_effect',
        'subtitle': 'subtitle', 'female subtitle': 'female_subtitle', 'character': 'character',
    }
    LOOK_LIMITS = ('user_input_bounds_t', 'user_input_bounds_l', 'user_input_bounds_b', 'user_input_bounds_r')
    CAMERA_EVENT_PROPERTIES = {
        'screen effects': ('screen_effect', 'screen_effect_delay', 'screen_effect_time'),
        'user input constraints': (*LOOK_LIMITS, 'user_input_bounds_delay', 'user_input_bounds_time', 'frictional_force'),
    }

    def save(self):
        super().save()
        pending_timeline = getattr(self, '_timeline_cue_settings', {})
        for export_prop, (scene, baseline) in pending_timeline.items():
            exports = dict(scene.get(export_prop, {}).items())
            exports[self._cinematic_destination_key()] = json.dumps(baseline)
            scene[export_prop] = exports
        pending_timeline.clear()
        for pending_attr, export_prop in (('_shot_script_settings', self.SHOT_SCRIPT_DESTINATIONS),
                                          ('_shot_control_settings', self.SHOT_CONTROL_DESTINATIONS)):
            pending_values = getattr(self, pending_attr, {})
            if pending_values:
                destination = self._cinematic_destination_key()
                for camera, values in pending_values.items():
                    exports = dict(camera.nwo.get(export_prop, {}).items())
                    exports[destination] = values
                    camera.nwo[export_prop] = exports
                pending_values.clear()
        pending = getattr(self, '_shot_effect_changes', None)
        if pending is not None:
            scene, layouts, baselines = pending
            scene[self.SHOT_EFFECT_LAYOUT] = layouts
            for camera, baseline in baselines.items():
                camera.nwo[self.SHOT_EFFECT_BASELINE] = baseline
            self._shot_effect_changes = None
        pending_events = getattr(self, '_camera_event_settings', {})
        if pending_events:
            destination = self._cinematic_destination_key()
            for camera, values in pending_events.items():
                exports = {key: dict(baseline.items()) for key, baseline in
                           camera.nwo.get(self.CAMERA_EVENT_DESTINATIONS, {}).items()}
                exports[destination] = values
                camera.nwo[self.CAMERA_EVENT_DESTINATIONS] = exports
            self._camera_event_settings = {}
        pending_lists = getattr(self, '_camera_event_list_settings', {})
        if pending_lists:
            destination = self._cinematic_destination_key()
            for (camera, name), values in pending_lists.items():
                _, exports_prop = self.CAMERA_EVENT_LIST_STORAGE[name]
                exports = dict(camera.nwo.get(exports_prop, {}).items())
                exports[destination] = json.dumps(values)
                camera.nwo[exports_prop] = exports
            self._camera_event_list_settings = {}
        pending_scales = getattr(self, '_effect_scale_settings', ())
        if pending_scales:
            destination = self._cinematic_destination_key()
            for event, scale in pending_scales:
                exports = dict(event.get(self.EFFECT_SCALE_DESTINATIONS, {}).items())
                exports[destination] = scale
                event[self.EFFECT_SCALE_DESTINATIONS] = exports
            self._effect_scale_settings = ()
        for settings, values in getattr(self, '_extra_dof_settings', ()):
            exports = dict(settings.get(self.EXTRA_DOF_DESTINATIONS, {}).items())
            exports[self._cinematic_destination_key()] = values
            settings[self.EXTRA_DOF_DESTINATIONS] = exports
        self._extra_dof_settings = ()

    def _camera_event_values(self, camera):
        return {name: getattr(camera, name) for properties in self.CAMERA_EVENT_PROPERTIES.values()
                for name in properties if camera.is_property_set(name)}

    def read_camera_event_settings(self, camera, effects, constraints, texture_movies):
        self._read_screen_effect_list(camera, effects, frame_base=1)
        self.read_input_constraints(camera, constraints)
        rows = []
        for path, frame, stop in texture_movies:
            item = camera.add_texture_movie()
            item.bink_movie = path
            item.frame_offset = frame - 1
            item.action = 'STOP' if stop else 'START'
            rows.append((item.name, (path, frame, stop)))
        camera[self.TEXTURE_MOVIE_BASELINE] = json.dumps({
            'authored': self._camera_event_list_values(camera.texture_movies, self._texture_movie_values),
            'rows': rows,
        })
        camera[self.CAMERA_EVENT_BASELINE] = self._camera_event_values(camera)

    def _read_screen_effect_list(self, camera, effects, frame_base):
        camera.screen_effects_initialized = True
        rows = []
        for effect in effects:
            item = camera.add_screen_effect()
            item.screen_effect = effect.screen_effect.RelativePathWithExtension
            item.delay = effect.frame - frame_base
            item.duration = 0 if effect.persist_entire_shot else max(0, effect.stop_frame - effect.frame)
            item.persist = effect.persist_entire_shot
            rows.append((item.name, self._screen_effect_signature(effect)))
        camera[self.SCREEN_EFFECT_BASELINE] = json.dumps({
            'authored': self._camera_event_list_values(camera.screen_effects, self._screen_effect_values),
            'rows': rows,
        })

    def read_input_constraints(self, camera, constraints):
        camera.input_constraints_initialized = True
        rows = []
        frame_base = int(self.game == 'halo2a')
        for constraint in constraints:
            item = camera.add_input_constraint()
            top, left, bottom, right = constraint.maximum_look_angles
            for name, angle in zip(self.LOOK_LIMITS, (top, -left, -bottom, right)):
                setattr(item, name, radians(angle))
            item.user_input_bounds_delay = constraint.frame - frame_base
            item.user_input_bounds_time = constraint.ticks
            item.frictional_force = constraint.frictional_force
            rows.append((item.name, self._input_constraint_signature(constraint)))
        camera[self.INPUT_CONSTRAINT_BASELINE] = json.dumps({
            'authored': self._camera_event_list_values(camera.input_constraints, self._input_constraint_values),
            'rows': rows,
        })

    def read_clip_planes(self, camera, clip_planes):
        rows = []
        frame_base = int(self.game in {'halo4', 'halo2a'})
        if clip_planes:
            camera.cinematic_auto_clip = False
        for signature in clip_planes:
            item = camera.add_clip_plane()
            item.center, item.direction = signature[:3], signature[3:6]
            item.frame_start, item.frame_end = signature[6] - frame_base, signature[7] - frame_base
            for name in signature[8:]:
                item.subjects.add().actor_name = name
            rows.append((item.name, signature))
        camera[self.CLIP_PLANE_BASELINE] = json.dumps({
            'authored': self._camera_event_list_values(camera.clip_planes, self._clip_plane_values),
            'rows': rows,
        })

    def read_reach_screen_effect(self, camera, effects, index, shot_count):
        if len(effects) > 1:
            self._read_screen_effect_list(camera, effects, frame_base=0)
        elif effects:
            effect = effects[0]
            camera.screen_effect = effect.screen_effect.RelativePathWithExtension
            camera.screen_effect_delay = effect.frame
            camera.screen_effect_time = effect.stop_frame - effect.frame
            if effect.stop_frame == effect.frame:
                camera['foundry_reach_zero_length_screen_effect'] = True
        camera[self.CAMERA_EVENT_BASELINE] = self._camera_event_values(camera)
        camera[self.SHOT_EFFECT_ORIGIN] = [index, shot_count]

    def _camera_event_snapshots(self, shot, actors, names):
        result = {}
        for name in names:
            field = shot.field(name)
            if field is not None:
                rows = field.as_block()
                if name == 'screen effects':
                    signatures = (self._screen_effect_signature(self._read_screen_effect(row)) for row in rows)
                elif name == 'user input constraints':
                    signatures = (self._input_constraint_signature(self._read_user_constraint(row)) for row in rows)
                elif name == 'texture movies':
                    signatures = (self._texture_movie_signature(row) for row in rows)
                else:
                    # Clipping subjects use object-table indices. Keep their names
                    # so the rows can be emitted against the rebuilt actor table.
                    result[name] = [(self._clip_plane_signature(row, actors), None) for row in rows]
                    continue
                result[name] = [(signature, rows.snapshot(i)) for i, signature in enumerate(signatures)]
        return result

    def _restore_camera_events(self, element, camera, destination, event_lists):
        authored = self._camera_event_values(camera.nwo)
        exports = camera.nwo.get(self.CAMERA_EVENT_DESTINATIONS, {})
        baseline = exports.get(self._cinematic_destination_key(), camera.nwo.get(self.CAMERA_EVENT_BASELINE, {}))
        self._camera_event_settings[camera] = authored
        restored = set()
        for name, properties in self.CAMERA_EVENT_PROPERTIES.items():
            if name in event_lists or name not in destination:
                continue
            if any(authored.get(prop) != baseline.get(prop) for prop in properties):
                continue
            block = self.block(element, name)
            block.clear()
            for _, snapshot in destination[name]:
                block.paste(len(block), snapshot)
            restored.add(name)
        return restored

    @staticmethod
    def _camera_event_tag_path(path):
        return path.strip().replace('/', '\\').casefold()

    def _screen_effect_signature(self, effect):
        path = effect.screen_effect.RelativePathWithExtension if effect.screen_effect is not None else ''
        return self._camera_event_tag_path(path), effect.frame, effect.stop_frame, effect.persist_entire_shot

    @staticmethod
    def _camera_event_list_values(items, describe):
        values = {}
        for item in items:
            if not item.name or item.name in values:
                item.name = uuid4().hex
            values[item.name] = describe(item)
        return values

    def _screen_effect_values(self, item):
        return [self._camera_event_tag_path(item.screen_effect), item.delay, item.duration, item.persist]

    def _screen_effect_frames(self, values, game_frame, frame_count):
        path, delay, duration, persist = values
        if not path:
            return None
        if self.game == 'reach':
            frame = game_frame(delay)
            stop = frame_count - 1 if persist else frame + game_frame(duration)
            return path, frame, stop, False
        frame = game_frame(delay) + 1
        return path, frame, 1 if persist else frame + game_frame(duration), persist

    @staticmethod
    def _input_constraint_signature(constraint):
        return (constraint.frame, constraint.ticks, *constraint.maximum_look_angles, constraint.frictional_force)

    def _input_constraint_values(self, item):
        return [item.user_input_bounds_delay, item.user_input_bounds_time,
                *(getattr(item, prop) for prop in self.LOOK_LIMITS), item.frictional_force]

    def _input_constraint_frames(self, values, game_frame, corinth=None):
        delay, duration, top, left, bottom, right, friction = values
        if corinth is None:
            corinth = self.game == 'halo2a'
        encode_angle = round if self.game in {'reach', 'halo2a'} else int
        return (game_frame(delay) + int(corinth), game_frame(duration),
                *(encode_angle(degrees(angle)) for angle in (top, -left, -bottom, right)), friction)

    def _texture_movie_signature(self, row):
        ref = self.reference(row, 'bink movie')
        path = self._camera_event_tag_path(ref.RelativePathWithExtension) if ref is not None else ''
        return path, self.value(row, 'frame'), row.field('flags').get_flag(self.TEXTURE_MOVIE_STOP_FLAG)

    def _texture_movie_values(self, item):
        return [self._camera_event_tag_path(item.bink_movie), item.frame_offset, item.action == 'STOP']

    @staticmethod
    def _texture_movie_frames(values, game_frame):
        path, offset, stop = values
        if path or stop:
            return path, game_frame(offset) + 1, stop

    def _clip_plane_signature(self, row, actors):
        subjects = [self.value(subject, 'index') for subject in self.block(row, 'subject objects')]
        return (*self.value(row, 'plane center').to_array(), *self.value(row, 'plane direction').to_array(),
                self.value(row, 'frame start'), self.value(row, 'frame end'),
                *(actors[index] for index in subjects if 0 <= index < len(actors)))

    def _clip_plane_values(self, item):
        names = []
        for subject in item.subjects:
            if subject.actor is not None:
                name = self._clip_actors_by_object.get(subject.actor)
                if name is None:
                    raise ExportCancelled(f'{subject.actor.name} is a clipping-plane subject and must be exported as a cinematic actor')
                names.append(name)
            elif subject.actor_name:
                names.append(subject.actor_name)
        return [*item.center, *item.direction, item.frame_start, item.frame_end, *names]

    def _clip_plane_frames(self, values, game_frame):
        frame_base = int(self.game in {'halo4', 'halo2a'})
        return (*values[:6], game_frame(values[6]) + frame_base, game_frame(values[7]) + frame_base, *values[8:])

    def _previous_camera_event_list(self, camera, name, game_frame, encode):
        key = self._cinematic_destination_key()
        baseline_prop, exports_prop = self.CAMERA_EVENT_LIST_STORAGE[name]
        exports = camera.get(exports_prop, {})
        saved = exports.get(key, camera.get(baseline_prop))
        if saved is not None:
            return json.loads(saved)

        legacy = camera.get(self.CAMERA_EVENT_DESTINATIONS, {}).get(
            key, camera.get(self.CAMERA_EVENT_BASELINE, {}))
        if name == 'screen effects':
            path = self._camera_event_tag_path(legacy.get('screen_effect', ''))
            duration = legacy.get('screen_effect_time', 0)
            if path:
                zero = self.game == 'reach' and camera.get('foundry_reach_zero_length_screen_effect', False)
                values = [path, legacy.get('screen_effect_delay', 0), duration, duration <= 0 and not zero]
                return {'authored': {'legacy': values}, 'rows': [('legacy', encode(values, game_frame))]}
        elif name == 'user input constraints':
            angles = [legacy.get(prop, 0.0) for prop in self.LOOK_LIMITS]
            if any(angles):
                values = [legacy.get('user_input_bounds_delay', 0), legacy.get('user_input_bounds_time', 0),
                          *angles, legacy.get('frictional_force', 0.0)]
                return {'authored': {'legacy': values}, 'rows': [('legacy', encode(values, game_frame))]}
        return {'authored': {}, 'rows': []}

    def _write_camera_event_list(self, element, camera, name, destination, game_frame, frame_count, *, camera_clips=()):
        if name == 'screen effects':
            authored = self._camera_event_list_values(camera.nwo.screen_effects, self._screen_effect_values)
            encode = partial(self._screen_effect_frames, frame_count=frame_count)
            write = self._write_screen_effect_row
        elif name == 'user input constraints':
            authored = self._camera_event_list_values(camera.nwo.input_constraints, self._input_constraint_values)
            encode, write = self._input_constraint_frames, self._write_input_constraint_row
        elif name == 'texture movies':
            authored = self._camera_event_list_values(camera.nwo.texture_movies, self._texture_movie_values)
            encode, write = self._texture_movie_frames, self._write_texture_movie_row
        else:
            authored = self._camera_event_list_values(camera.nwo.clip_planes, self._clip_plane_values)
            encode, write = self._clip_plane_frames, self._write_clip_plane_row
        previous = self._previous_camera_event_list(camera.nwo, name, game_frame, encode)
        generated = {key: encode(values, game_frame) for key, values in authored.items()}
        match_key = self._screen_effect_cue_key if self.game == 'reach' and name == 'screen effects' else None
        output = self._merge_cue_rows(authored, generated, previous, destination, match_key=match_key)
        self._write_cue_rows(element, name, output, write)
        self._camera_event_list_settings[camera, name] = self._cue_baseline(authored, output)
        added = []
        if camera_clips:
            block = self.block(element, name)
            written = {tuple(signature) for _, signature, _ in output}
            for signature in camera_clips:
                if signature not in written:
                    write(block[block.add()], signature)
                    added.append(signature)
        return added

    @staticmethod
    def _screen_effect_cue_key(signature):
        return tuple(signature[:2])

    @staticmethod
    def _merge_cue_rows(authored, generated, previous, destination, *, adopt_exact=False, match_duplicates=False,
                        match_key=None):
        previous_rows = previous['rows']
        previous_authored = previous['authored']
        snapshots = destination or ()
        # Bind exact records first so a native removal can be distinguished
        # from a timing or reference edit on a neighboring entry.
        by_signature = defaultdict(deque)
        for index, (signature, _) in enumerate(snapshots):
            by_signature[signature].append(index)
        bindings = {}
        unmatched = []
        matched_positions = set()
        if match_duplicates and len(previous_rows) == len(snapshots):
            counts = Counter(tuple(signature) for _, signature in previous_rows)
            for index, (key, signature) in enumerate(previous_rows):
                signature = tuple(signature)
                if counts[signature] > 1 and signature == snapshots[index][0]:
                    bindings[index] = key
                    by_signature[signature].remove(index)
                    matched_positions.add(index)
        for index, (key, signature) in enumerate(previous_rows):
            if index in matched_positions:
                continue
            matches = by_signature[tuple(signature)]
            if matches:
                bindings[matches.popleft()] = key
            else:
                unmatched.append((key, signature))
        if match_key is not None and unmatched:
            # A timing edit can still identify a cue when its tag and start
            # frame identify it uniquely among the unbound rows.
            candidates = defaultdict(list)
            for index, (signature, _) in enumerate(snapshots):
                if index not in bindings:
                    candidates[match_key(signature)].append(index)
            counts = Counter(match_key(signature) for _, signature in unmatched)
            remaining = []
            for key, signature in unmatched:
                identity = match_key(signature)
                indices = candidates[identity]
                if counts[identity] == len(indices) == 1:
                    index = indices[0]
                    bindings[index] = key
                    by_signature[snapshots[index][0]].remove(index)
                else:
                    remaining.append((key, signature))
            unmatched = remaining
        adopted = {}
        if adopt_exact:
            for key, signature in generated.items():
                if key not in previous_authored and by_signature[tuple(signature)]:
                    bindings[by_signature[tuple(signature)].popleft()] = key
                    adopted[key] = authored[key]
        if len(previous_rows) + len(adopted) == len(snapshots):
            available = (index for index in range(len(snapshots)) if index not in bindings)
            bindings.update(zip(available, (key for key, _ in unmatched)))
        previous_authored = previous_authored | adopted

        output = []
        handled = set()
        for index, (signature, snapshot) in enumerate(snapshots):
            key = bindings.get(index, '')
            if not key:
                output.append((key, signature, snapshot))
                continue
            handled.add(key)
            replacement = generated.get(key)
            if replacement is None:
                continue
            if authored[key] == previous_authored.get(key):
                output.append((key, signature, snapshot))
            else:
                output.append((key, replacement, None))
        order = {key: index for index, key in enumerate(authored)}
        for key, values in reversed(tuple(authored.items())):
            if key in handled or generated[key] is None or (destination is not None and values == previous_authored.get(key)):
                continue
            # Place a newly authored row before its next surviving neighbor.
            slot = next((i for i, (name, _, _) in enumerate(output) if order.get(name, -1) > order[key]),
                        len(output))
            output.insert(slot, (key, generated[key], None))
        return output

    def _write_cue_rows(self, element, name, output, write):
        rows = self.block(element, name)
        rows.clear()
        for _, signature, snapshot in output:
            if snapshot is not None:
                rows.paste(len(rows), snapshot)
            else:
                write(rows[rows.add()], signature)

    @staticmethod
    def _cue_baseline(authored, output):
        return {'authored': authored, 'rows': [(key, signature) for key, signature, _ in output]}

    def _write_screen_effect_row(self, record, signature):
        path, start, stop, persist = signature
        self.set_reference(record, 'screen effect', path)
        self._write_value(record, 'frame', start)
        self._write_value(record, 'stop frame', stop)
        if self.game != 'reach':
            self.required_field(record, 'flags').set_flag('Persist Entire Shot', persist)

    def _write_input_constraint_row(self, record, signature):
        frame, ticks, top, left, bottom, right, friction = signature
        self._write_value(record, 'frame', frame)
        self._write_value(record, 'ticks', ticks)
        self._write_vector(record, 'maximum look angles', (top, left, bottom, right))
        self._write_value(record, 'frictional force', friction)

    def _write_texture_movie_row(self, record, signature):
        path, frame, stop = signature
        self.set_reference(record, 'bink movie', path or None)
        self._write_value(record, 'frame', frame)
        self.required_field(record, 'flags').set_flag(self.TEXTURE_MOVIE_STOP_FLAG, stop)

    def _write_clip_plane_row(self, record, signature):
        for name in signature[8:]:
            if name.casefold() not in self._clip_actor_indices:
                raise ExportCancelled(f'{name} is a clipping-plane subject and must be exported as a cinematic actor')
        self._write_vector(record, 'plane center', signature[:3])
        self._write_vector(record, 'plane direction', signature[3:6])
        self._write_value(record, 'frame start', signature[6])
        self._write_value(record, 'frame end', signature[7])
        subjects = self.block(record, 'subject objects')
        for name in signature[8:]:
            self._write_value(subjects[subjects.add()], 'index', self._clip_actor_indices[name.casefold()])

    def _shot_effect_values(self, element):
        settings = self.required_field(element, 'settings flags')
        labels = {name.casefold(): name for name in settings.options().names}
        return {
            name: (self.reference(element, name),
                   settings.get_flag(labels[f'{name} - clear'.casefold()]),
                   settings.get_flag(labels[f'{name} - persist across shots'.casefold()]))
            for name in self.SHOT_EFFECTS
        }

    def read_shot_effects(self, element, camera, index, shot_count):
        values = {}
        for name, (ref, clear, persist) in self._shot_effect_values(element).items():
            prop = self.SHOT_EFFECTS[name]
            values[prop] = ref.RelativePathWithExtension if ref is not None else ''
            values[f'{prop}_option'] = 'CLEAR' if clear else 'PERSIST' if persist else 'DEFAULT'
        for prop, value in values.items():
            setattr(camera.nwo, prop, value)
        camera.nwo[self.SHOT_EFFECT_BASELINE] = values
        camera.nwo[self.SHOT_EFFECT_ORIGIN] = [index, shot_count]

    def _cinematic_destination_key(self):
        return blake2s(self.path.casefold().encode('utf-8'), digest_size=16).hexdigest()

    def _match_shot_effects(self, shots, scene):
        rows = self.block(self.tag.root(), 'shots')
        layouts = {key: dict(layout.items()) for key, layout in scene.get(self.SHOT_EFFECT_LAYOUT, {}).items()}
        path_key = self._cinematic_destination_key()
        previous = layouts.get(path_key)
        cameras = [shot.camera.original for shot in shots]
        matches = [None] * len(shots)
        known_layout = previous is not None and previous.get('count') == len(rows)
        if known_layout:
            by_camera = defaultdict(deque)
            for index in range(len(rows)):
                by_camera[previous.get(str(index))].append(index)
            for slot, camera in enumerate(cameras):
                if by_camera[camera]:
                    matches[slot] = by_camera[camera].popleft()
        elif previous is None and len(rows):
            # Existing tags written before camera identities were saved use
            # imported shot order, or the current order for authored scenes.
            origins = [tuple(camera.nwo.get(self.SHOT_EFFECT_ORIGIN, ())) for camera in cameras]
            if any(origins):
                for slot, origin in enumerate(origins):
                    if origin and origin[1] == len(rows) and origins.count(origin) == 1:
                        matches[slot] = origin[0]
            elif len(rows) == len(shots):
                matches = list(range(len(rows)))
        old = ([self._shot_effect_values(rows[i]) if i is not None else None for i in matches]
               if self.game == 'halo2a' else [])
        # Keep matched destination events across the shot rebuild, including empty blocks.
        actors = [self.value(row, 'name') for row in self.block(self.tag.root(), 'objects')]
        if self.game == 'halo2a':
            names = self.CAMERA_EVENT_LIST_STORAGE
        elif self.game == 'reach':
            names = ('screen effects', 'user input constraints', 'clip')
        else:
            names = ('clip',)
        self._clip_shot_matches = matches
        self._clip_scene = scene
        self._previous_camera_events = [self._camera_event_snapshots(rows[i], actors, names) if i is not None else {}
                                        for i in matches]
        self._camera_event_settings = {}

        # Out-of-scope rows are not rebuilt in current-shot export.
        layout = {'count': len(shots)}
        for i, (shot, camera) in enumerate(zip(shots, cameras)):
            if shot.frames or (not known_layout and matches[i] == i):
                layout[str(i)] = camera
            elif known_layout and (camera := previous.get(str(i))) is not None:
                layout[str(i)] = camera
        layouts[path_key] = layout
        baselines = {}
        self._shot_effect_changes = scene, layouts, baselines
        return matches, old, baselines

    def _write_shot_effects(self, element, camera, previous, baselines, set_option):
        baseline = dict(camera.nwo.get(self.SHOT_EFFECT_BASELINE, {}).items())
        values = {}
        for name, prop in self.SHOT_EFFECTS.items():
            option_prop = f'{prop}_option'
            path, option = getattr(camera.nwo, prop).strip(), getattr(camera.nwo, option_prop)
            path = self.reference_from_path(path).RelativePathWithExtension if path else ''
            values.update({prop: path, option_prop: option})
            # A camera edit can change one setting without overriding the other.
            if previous is not None:
                ref, clear, persist = previous[name]
                old_path = baseline.get(prop)
                path_edited = (path.casefold() != old_path.casefold() if old_path is not None
                               else camera.nwo.is_property_set(prop))
                option_edited = (option != baseline[option_prop] if option_prop in baseline
                                 else camera.nwo.is_property_set(option_prop))
            else:
                path_edited = option_edited = True
            self.set_reference(element, name, (path or None) if path_edited else ref)
            if option_edited:
                clear, persist = option == 'CLEAR', option == 'PERSIST'
            set_option(name, clear, persist)
        baselines[camera] = values

    def shot_frame_counts(self):
        counts = [self.value(shot, 'frame count') for shot in self.block(self.tag.root(), 'shots')]
        if any(count < 0 for count in counts):
            raise ValueError('Negative cinematic shot frame count')
        return counts

    def _write_value(self, element, name, value):
        self.required_field(element, name).set(value)
        self.tag_has_changes = True

    def _write_script(self, element, name, text):
        script = self.required_field(element, name).as_struct()
        if script is None:
            raise TypeError(f'{self.path}: {name!r} is not a script structure')
        self._write_value(script, 'script', encode_script_data(text))

    def _write_reach_shot_scripts(self, element, camera, previous, scripts):
        settings = camera.nwo
        baseline = settings.get(self.SHOT_SCRIPT_DESTINATIONS, {}).get(
            self._cinematic_destination_key(), settings.get(self.SHOT_SCRIPT_BASELINE, {}))
        for name, text in scripts.items():
            if name in baseline:
                edited = text != baseline[name]
            else:
                edited = any(settings.is_property_set(name + suffix) for suffix in ('', '_text', '_use_text'))
            if previous is None or edited:
                self._write_script(element, name, text)
            else:
                script = self.required_field(element, name).as_struct()
                self._write_value(script, 'script', previous[name])
        self._shot_script_settings[camera] = scripts

    def _shot_control_values(self, element):
        values = {prop: field.value for name, prop in self.SHOT_CONTROL_SCALARS.items()
                  if (field := element.field(name)) is not None}
        flags = self.required_field(element, 'flags')
        values.update({prop: name in flags.options().names and flags.get_flag(name)
                       for name, prop in self.SHOT_CONTROL_FLAGS.items()})
        return values

    def read_shot_controls(self, element, camera):
        for prop, value in self._shot_control_values(element).items():
            setattr(camera, prop, value)
        if self.game == 'reach':
            camera[self.SHOT_CONTROL_BASELINE] = {prop: getattr(camera, prop)
                                                  for prop in (*self.SHOT_CONTROL_SCALARS.values(),
                                                               *self.SHOT_CONTROL_FLAGS.values())}

    def _write_shot_controls(self, element, camera, previous, *, original=None):
        values = {prop: getattr(camera, prop)
                  for prop in (*self.SHOT_CONTROL_SCALARS.values(), *self.SHOT_CONTROL_FLAGS.values())}
        merged = values
        if original is not None:
            settings = original.nwo
            baseline = settings.get(self.SHOT_CONTROL_DESTINATIONS, {}).get(
                self._cinematic_destination_key(), settings.get(self.SHOT_CONTROL_BASELINE, {}))
            if previous is not None:
                merged = previous | {
                    prop: value for prop, value in values.items()
                    if (value != baseline[prop] if prop in baseline else settings.is_property_set(prop))
                }
            self._shot_control_settings[original] = values
        for name, prop in self.SHOT_CONTROL_SCALARS.items():
            if element.field(name) is not None:
                self._write_value(element, name, merged[prop])
        flags = self.required_field(element, 'flags')
        for name, prop in self.SHOT_CONTROL_FLAGS.items():
            if name in flags.options().names:
                flags.set_flag(name, merged[prop])

    def _write_vector(self, element, name, value):
        field = self.required_field(element, name)
        field.set(type(field.value)(*value))
        self.tag_has_changes = True

    def _shot_elements(self, shots, rebuild=False):
        elements = self.block(self.tag.root(), 'shots')
        if rebuild:
            elements.clear()
            for _ in shots:
                elements.add()
        if len(elements) != len(shots):
            raise ValueError(
                f'{self.path}: expected {len(shots)} shot records, found {len(elements)}')
        return elements

    def write_shot_settings(self, shots, corinth, script_from_text, rebuild=False, *, blender_scene=None):
        shot_effects = self.game == 'halo2a' and blender_scene is not None
        preserve_reach_settings = self.game == 'reach' and blender_scene is not None
        matches = None
        if blender_scene is not None:
            matches, previous_effects, baselines = self._match_shot_effects(shots, blender_scene.nwo)
        if preserve_reach_settings:
            self._extra_camera_shot_matches = matches
            rows = self.block(self.tag.root(), 'shots')
            previous_scripts = [
                {name: bytes(self.value(self.required_field(rows[index], name).as_struct(), 'script'))
                 for name in ('header', 'footer')} if index is not None else None
                for index in matches
            ]
            previous_controls = [self._shot_control_values(rows[index]) if index is not None else None
                                 for index in matches]
            self._shot_script_settings = {}
            self._shot_control_settings = {}
        for index, (element, shot) in enumerate(zip(self._shot_elements(shots, rebuild), shots)):
            if not shot.frames:
                continue
            camera = shot.camera.nwo
            scripts = {name: script_from_text(corinth, getattr(camera, name), getattr(camera, name + '_text'),
                                           getattr(camera, name + '_use_text'))
                       for name in ('header', 'footer')}
            if preserve_reach_settings:
                self._write_reach_shot_scripts(element, shot.camera.original, previous_scripts[index], scripts)
                self._write_shot_controls(element, camera, previous_controls[index], original=shot.camera.original)
            else:
                for name, text in scripts.items():
                    self._write_script(element, name, text)
                self._write_shot_controls(element, camera, None)

            if corinth:
                settings = self.required_field(element, 'settings flags')
                flag_names = {name.casefold(): name for name in settings.options().names}

                def set_option(name, clear, persist):
                    settings.set_flag(flag_names[f'{name} - clear'.casefold()], clear)
                    settings.set_flag(flag_names[f'{name} - persist across shots'.casefold()], persist)

                def write_option(name, option):
                    set_option(name, option == 'CLEAR', option == 'PERSIST')

                set_scalars = camera.lightmap_direct_scalar != 1.0 or camera.lightmap_indirect_scalar != 1.0
                settings.set_flag('Lightmap Scalars - set', set_scalars)
                self._write_value(element, 'Lightmap Direct Scalar', camera.lightmap_direct_scalar)
                self._write_value(element, 'Lightmap Indirect Scalar', camera.lightmap_indirect_scalar)
                write_option('Lightmap Scalars', camera.lightmap_scalar_option)
                settings.set_flag('Sun Scalar - set', camera.sun_scalar != 1.0)
                self._write_value(element, 'Sun Scalar', camera.sun_scalar)
                write_option('Sun Scalar', camera.sun_scalar_option)
                for field_name, path, option in (
                        ('Atmosphere Fog', camera.atmosphere_fog, camera.atmosphere_fog_option),
                        ('Camera Effects', camera.camera_effects, camera.camera_effects_option),
                        ('Cubemap', camera.cubemap, camera.cubemap_option)):
                    if not shot_effects or field_name not in self.SHOT_EFFECTS:
                        if path.strip():
                            self.set_reference(element, field_name, path)
                        write_option(field_name, option)
                if shot_effects:
                    self._write_shot_effects(element, shot.camera.original, previous_effects[index],
                                             baselines, set_option)
                settings.set_flag('Disable All Lightmap Shadows', camera.disable_all_lightmap_shadows)
            self.tag_has_changes = True
        return matches

    def write_camera_frames(self, shots, corinth, rebuild=False):
        for element, shot in zip(self._shot_elements(shots, rebuild), shots):
            if not getattr(shot, 'in_scope', True):
                continue
            self._write_value(element, 'frame count', shot.frame_count)
            frame_data = self.block(element, 'frame data')
            frame_data.clear()
            for frame in shot.frames:
                frame_element = frame_data[frame_data.add()]
                camera_frame = self.required_field(frame_element, 'camera frame').as_struct()
                if camera_frame is None:
                    raise TypeError(f'{self.path}: camera frame is not a struct')
                self._write_camera_payload(camera_frame, frame, corinth)
            self.tag_has_changes = True

    def _write_camera_payload(self, camera, frame, corinth, *, dof=None):
        dynamic = self.required_field(camera, 'dynamic data').as_struct() if corinth else camera
        constant = self.required_field(camera, 'constant data').as_struct() if corinth else camera
        if dynamic is None or constant is None:
            raise TypeError(f'{self.path}: camera data is not a struct')
        for name, value in (('camera position', frame.position),
                            ('camera forward', frame.forward), ('camera up', frame.up)):
            self._write_vector(dynamic, name, value)
        names = ('focal length', 'depth of field', 'near focal plane distance', 'far focal plane distance')
        names += (('near focal depth', 'far focal depth', 'near blur amount', 'far blur amount')
                  if corinth else ('focal depth', 'blur amount'))
        if self.game in {'halo3', 'halo3odst'}:
            names += ('horizontal field of view', 'horizontal film aperture')
        for name in names:
            attribute = {'horizontal field of view': 'horizontal_fov',
                         'horizontal film aperture': 'film_aperture'}.get(name, name.replace(' ', '_'))
            value = dof[name] if dof is not None and name in dof else getattr(frame, attribute)
            self._write_value(constant, name, value)

    @classmethod
    def extra_dof_samples(cls, frames):
        return [float(getattr(frame, name.replace(' ', '_')))
                for frame in frames for name in cls.REACH_DOF_FIELDS]

    def _reach_extra_dof(self, track, existing_shots, shots):
        settings = track.settings
        imported = settings.get(self.EXTRA_DOF_BASELINE, {})
        destinations = settings.get(self.EXTRA_DOF_DESTINATIONS, {})
        previous = destinations.get(self._cinematic_destination_key())
        baselines = dict(previous.items()) if previous is not None else {}
        matches = self._extra_camera_shot_matches
        merged = {}
        width = len(self.REACH_DOF_FIELDS)
        for index, (shot, frames, match) in enumerate(zip(shots, track.shots, matches)):
            if not shot.in_scope:
                continue
            authored = self.extra_dof_samples(frames)
            baselines[str(index)] = authored
            if match is None or match >= len(existing_shots):
                continue
            block = self.block(existing_shots[match], 'frame data')
            if len(block) != len(frames):
                continue
            origin = shot.camera.original.nwo.get(self.SHOT_EFFECT_ORIGIN)
            baseline = previous.get(str(match)) if previous is not None else None
            if baseline is None and origin:
                baseline = imported.get(str(origin[0]))
            if baseline is None:
                if not origin:
                    continue
                # Older Blender files have no record of the last authored
                # samples. Preserve the destination while establishing one.
                baseline = authored
            if len(baseline) != len(authored):
                continue
            native = (self.required_field(row, 'frame data').as_struct() for row in block)
            values = (self.value(row, name) for row in native for name in self.REACH_DOF_FIELDS)
            selected = [outside if current == before else current
                        for current, before, outside in zip(authored, baseline, values, strict=True)]
            merged[index] = [dict(zip(self.REACH_DOF_FIELDS, selected[start:start + width]))
                             for start in range(0, len(selected), width)]
        self._extra_dof_settings.append((settings, baselines))
        return merged

    def validate_extra_camera_frames(self, tracks, shots, rebuild=True):
        """Validate everything before changing either main or extra shot arrays."""
        field = self.tag.root().field('extra camera frame data')
        if field is None:
            if tracks:
                raise ValueError(f'{self.path}: extra cameras are unavailable in this tag layout')
            return
        if rebuild and tracks and any(not getattr(shot, 'in_scope', True) for shot in shots):
            raise ValueError('Rebuilding extra camera tracks requires exporting all shots')
        names = [track.name for track in tracks]
        if any(not name.strip() for name in names) or len(set(names)) != len(names):
            raise ValueError('Extra camera export names must be nonempty and unique')
        for track in tracks:
            if not track.camera_type.strip() or len(track.shots) != len(shots):
                raise ValueError(f'Extra camera {track.name}: invalid type or shot count')
            for shot, frames in zip(shots, track.shots):
                if getattr(shot, 'in_scope', True) and len(frames) != shot.frame_count:
                    raise ValueError(f'Extra camera {track.name}: frame count differs from the main shot')
                for frame in frames:
                    axes = (*frame.position, *frame.forward, *frame.up, frame.focal_length)
                    if not all(isfinite(v) for v in axes) or frame.focal_length <= 0:
                        raise ValueError(f'Extra camera {track.name}: invalid camera values')
                    cross = tuple(frame.forward[(i+1)%3] * frame.up[(i+2)%3]
                                  - frame.forward[(i+2)%3] * frame.up[(i+1)%3] for i in range(3))
                    if sum(v*v for v in cross) < 1e-12:
                        raise ValueError(f'Extra camera {track.name}: degenerate camera axes')
        if rebuild:
            return
        existing = field.as_block()
        identities = [(self.value(e, 'name'), self.value(e, 'type')) for e in existing]
        if len(identities) != len(tracks) or set(identities) != {(t.name, t.camera_type) for t in tracks}:
            raise ValueError('Extra cameras were added, renamed, or removed; export all shots first')
        if self.shot_frame_counts() != [s.frame_count for s in shots]:
            raise ValueError('Cinematic shot boundaries changed; export all shots first')
        for extra in existing:
            extra_shots = self.block(extra, 'shots')
            if len(extra_shots) != len(shots) or any(
                    len(self.block(e, 'frame data')) != s.frame_count for e, s in zip(extra_shots, shots)):
                raise ValueError('Extra camera shot layout changed; export all shots first')

    def write_extra_camera_frames(self, tracks, shots, corinth, rebuild=True):
        self.validate_extra_camera_frames(tracks, shots, rebuild)
        field = self.tag.root().field('extra camera frame data')
        if field is None:
            return
        extras = field.as_block()
        dof_by_track = {}
        if self.game == 'reach' and hasattr(self, '_extra_camera_shot_matches'):
            self._extra_dof_settings = []
            current = {(self.value(row, 'name'), self.value(row, 'type')): row for row in extras}
            for track in tracks:
                if not hasattr(track, 'settings'):
                    continue
                row = current.get((track.name, track.camera_type))
                existing = self.block(row, 'shots') if row is not None else ()
                dof_by_track[track.name] = self._reach_extra_dof(track, existing, shots)
        if rebuild:
            extras.clear()
            for track in tracks:
                extra = extras[extras.add()]
                self._write_value(extra, 'name', track.name)
                self._write_value(extra, 'type', track.camera_type)
                for _ in shots:
                    self.block(extra, 'shots').add()
        by_name = {self.value(extra, 'name'): extra for extra in extras}
        for track in tracks:
            extra_shots = self.block(by_name[track.name], 'shots')
            for index, (shot, extra_shot, frames) in enumerate(zip(shots, extra_shots, track.shots)):
                if not getattr(shot, 'in_scope', True):
                    continue
                block = self.block(extra_shot, 'frame data')
                block.clear()
                dof = dof_by_track.get(track.name, {}).get(index)
                for sample, frame in enumerate(frames):
                    element = block[block.add()]
                    self.required_field(element, 'flags').set_flag('enabled', bool(frame.enabled))
                    self._write_camera_payload(self.required_field(element, 'frame data').as_struct(), frame, corinth,
                                               dof=dof[sample] if dof is not None else None)
        self.tag_has_changes = True

    def extra_camera_tracks(self):
        """Detach auxiliary frames from the tag, including inactive samples."""
        field = self.tag.root().field('extra camera frame data')
        if field is None:
            return []
        counts = self.shot_frame_counts()
        tracks = []
        for extra in field.as_block():
            shots = []
            for shot in self.block(extra, 'shots'):
                frames = []
                for element in self.block(shot, 'frame data'):
                    camera = self.required_field(element, 'frame data').as_struct()
                    dynamic = camera.field('dynamic data')
                    constant = camera.field('constant data')
                    dynamic = dynamic.as_struct() if dynamic is not None else camera
                    constant = constant.as_struct() if constant is not None else camera
                    frame = SimpleNamespace(enabled=self.required_field(element, 'flags').get_flag('enabled'))
                    for name, attribute in (('camera position', 'position'), ('camera forward', 'forward'), ('camera up', 'up')):
                        setattr(frame, attribute, tuple(self.value(dynamic, name).to_array()))
                    for name in ('focal length', 'depth of field', 'near focal plane distance', 'far focal plane distance',
                                 'focal depth', 'blur amount', 'near focal depth', 'far focal depth',
                                 'near blur amount', 'far blur amount'):
                        item = constant.field(name)
                        setattr(frame, name.replace(' ', '_'), item.value if item is not None else 0)
                    for name, attribute in (('horizontal field of view', 'horizontal_fov'), ('horizontal film aperture', 'film_aperture')):
                        item = constant.field(name)
                        setattr(frame, attribute, item.value if item is not None else None)
                    frame.lens = frame.focal_length
                    frames.append(frame)
                shots.append(frames)
            if len(shots) != len(counts) or any(len(frames) != count for frames, count in zip(shots, counts)):
                raise ValueError(f'{self.path}: extra camera shots do not match the main camera')
            tracks.append(SimpleNamespace(name=self.value(extra, 'name'), camera_type=self.value(extra, 'type'), shots=shots))
        return tracks

    def write_camera_shots(self, shots, corinth, script_from_text, rebuild=False, *, blender_scene=None):
        self.write_shot_settings(shots, corinth, script_from_text, rebuild, blender_scene=blender_scene)
        self.write_camera_frames(shots, corinth)

    def write_camera_events(self, shots, corinth, game_frame, *, actors=()):
        previous = getattr(self, '_previous_camera_events', None)
        halo2a = corinth and self.game == 'halo2a'
        self._camera_event_list_settings = {}
        clip_scene = getattr(self, '_clip_scene', None)
        saved_clips = (clip_scene.get(self.AUTO_CLIP_DESTINATIONS, {}).get(self._cinematic_destination_key())
                       if clip_scene is not None else None)
        old_auto = json.loads(saved_clips) if saved_clips else {}
        auto = old_auto.copy()
        matches = getattr(self, '_clip_shot_matches', range(len(shots)))
        self._clip_actors_by_object = {actor.ob: actor.name for actor in actors}
        self._clip_actor_indices = {self.value(row, 'name').casefold(): index for index, row in
                                    enumerate(self.block(self.tag.root(), 'objects'))}
        for index, (element, shot) in enumerate(zip(self._shot_elements(shots), shots)):
            if not getattr(shot, 'in_scope', True):
                continue
            camera = shot.camera.nwo
            event_lists = []
            clip_field = element.field('clip')
            if clip_field is not None:
                event_lists.append('clip')
            if halo2a:
                event_lists.append('texture movies')
            if halo2a or self.game == 'reach':
                if camera.screen_effects_initialized or camera.screen_effects:
                    event_lists.append('screen effects')
            if (halo2a or self.game == 'reach') and (camera.input_constraints_initialized or camera.input_constraints):
                event_lists.append('user input constraints')
            destination = previous[index] if previous is not None else {}
            restored = (self._restore_camera_events(element, shot.camera.original, destination, event_lists)
                        if previous is not None else ())
            for name in event_lists:
                snapshots = destination.get(name)
                generated = ()
                if name == 'clip':
                    def signature(values):
                        # Compare with the float32 values stored by the tag writer.
                        return (*unpack('<6f', pack('<6f', *values[:6])), *values[6:])

                    old_rows = old_auto.get(str(matches[index]), ())
                    prior = Counter(tuple(values) for values in old_rows)
                    manual = []
                    for values, snapshot in reversed(snapshots or ()):
                        if prior[values]:
                            prior[values] -= 1
                        else:
                            manual.append((values, snapshot))
                    snapshots = list(reversed(manual)) if snapshots is not None else None
                    samples = getattr(shot, 'camera_clips', None)
                    if samples is not None:
                        generated = [signature(self._clip_plane_frames(values, lambda offset: offset))
                                     for values in samples.rows]
                    elif not getattr(shot, 'frames', ()):
                        # An object-only export has no camera or bounds samples.
                        generated = [tuple(values) for values in old_rows
                                     if all(name.casefold() in self._clip_actor_indices for name in values[8:])]
                added = self._write_camera_event_list(element, shot.camera.original, name, snapshots,
                                                      game_frame, shot.frame_count, camera_clips=generated)
                if name == 'clip':
                    auto[str(index)] = added
            if 'screen effects' not in restored and 'screen effects' not in event_lists:
                self._write_screen_effect(element, camera, shot.frame_count, corinth, game_frame)
            if (self.game != 'halo3' and 'user input constraints' not in restored
                    and 'user input constraints' not in event_lists):
                self._write_user_constraint(element, camera, corinth, game_frame)
        if clip_scene is not None:
            if not hasattr(self, '_timeline_cue_settings'):
                self._timeline_cue_settings = {}
            self._timeline_cue_settings[self.AUTO_CLIP_DESTINATIONS] = clip_scene, auto
        self.tag_has_changes = True

    def _write_screen_effect(self, element, camera, frame_count, corinth, game_frame):
        path = camera.screen_effect.strip()
        field = element.field('screen effects')
        if field is None:
            if path:
                raise ValueError(f'{self.path}: screen effects are unavailable in this tag layout')
            return
        rows = field.as_block()
        rows.clear()
        if not path:
            return
        record = rows[rows.add()]
        self.set_reference(record, 'screen effect', path)
        frame = game_frame(camera.screen_effect_delay) + int(corinth)
        self._write_value(record, 'frame', frame)
        if camera.screen_effect_time > 0:
            self._write_value(record, 'stop frame', frame + game_frame(camera.screen_effect_time))
        elif (self.game == 'reach' and camera.get('foundry_reach_zero_length_screen_effect', False)
              and all(getattr(camera, prop) == camera[self.CAMERA_EVENT_BASELINE].get(prop)
                      for prop in self.CAMERA_EVENT_PROPERTIES['screen effects'])):
            self._write_value(record, 'stop frame', frame)
        elif corinth:
            self._write_value(record, 'stop frame', 1)
            self.required_field(record, 'flags').set_flag('Persist Entire Shot', True)
        else:
            self._write_value(record, 'stop frame', frame_count - 1)

    def _write_user_constraint(self, element, camera, corinth, game_frame):
        angles = tuple(getattr(camera, name) for name in self.LOOK_LIMITS)
        field = element.field('user input constraints')
        if field is None:
            if any(angles):
                raise ValueError(f'{self.path}: user-input constraints are unavailable in this tag layout')
            return
        rows = field.as_block()
        rows.clear()
        if not any(angles):
            return
        signature = self._input_constraint_frames(self._input_constraint_values(camera), game_frame, corinth)
        self._write_input_constraint_row(rows[rows.add()], signature)

    @classmethod
    def timeline_event_id(cls, event, prop, used=()):
        key = event.get(prop)
        if not key or key in used:
            key = uuid4().hex
            event[prop] = key
        return key

    def foley_signature(self, path, frame, stop):
        return [self._camera_event_tag_path(path), frame, stop]

    def _native_foley_signature(self, row):
        reference = self.reference(row, r'music\foley')
        path = reference.RelativePathWithExtension if reference is not None else ''
        return self.foley_signature(path, self.value(row, 'frame'),
                                    self.required_field(row, 'flags').get_flag(self.FOLEY_STOP_FLAG))

    def _native_script_signature(self, row):
        script = self.required_field(row, 'script').as_struct()
        text = bytes(self.value(script, 'script')).rstrip(b'\x00').decode('utf-8-sig')
        return self.value(row, 'frame'), text

    def effect_signature(self, path, frame, marker, actor):
        return [frame, self._camera_event_tag_path(path), marker or '', (actor or '').casefold()]

    def dialogue_signature(self, event, frame, *, normalize=True):
        sounds = [event.dialogue, event.female_dialogue]
        if normalize:
            sounds = [self._camera_event_tag_path(getattr(path, 'RelativePathWithExtension', path) or '')
                      for path in sounds]
        return [frame, *sounds, *(getattr(event, prop) for prop in self.DIALOGUE_VALUES.values())]

    @staticmethod
    def function_signature(event, frame):
        value, ticks = unpack('<2f', pack('<2f', event.value, event.interpolation_time))
        return [event.object.casefold(), event.function_name, frame, value, ticks, event.clear_function]

    def snapshot_function_keys(self):
        root = self.tag.root()
        actors = [self.value(row, 'name') for row in self.block(root, 'objects')]
        snapshots = []
        for shot in self.block(root, 'shots'):
            rows = []
            for group in self.block(shot, 'object functions'):
                index = self.value(group, 'object')
                actor = actors[index].casefold() if 0 <= index < len(actors) else ''
                name = self.value(group, 'function name')
                keys = self.block(group, 'keyframes')
                for i, key in enumerate(keys):
                    signature = (actor, name, self.value(key, 'frame'), self.value(key, 'value'),
                                 self.value(key, 'interpolation time'), key.field('flags').get_flag(self.FUNCTION_CLEAR_FLAG))
                    rows.append((signature, keys.snapshot(i)))
            snapshots.append(rows)
        return snapshots

    def _native_dialogue_signature(self, row):
        sounds = [self.reference(row, name) for name in ('dialogue', 'female dialogue')]
        return [self.value(row, 'frame'),
                *(self._camera_event_tag_path(path.RelativePathWithExtension if path else '') for path in sounds),
                *(self.value(row, name) for name in self.DIALOGUE_VALUES)]

    def snapshot_timeline_cues(self, name, *, skip_player_weapon_clones=False):
        if name == 'effects':
            actors = [self.value(row, 'name') for row in self.block(self.tag.root(), 'objects')]

            def signature(row):
                effect = self.reference(row, 'effect')
                parent = self.value(row, 'marker parent')
                actor = actors[parent] if 0 <= parent < len(actors) else ''
                return self.effect_signature(effect.RelativePathWithExtension if effect else '',
                                             self.value(row, 'frame'), self.value(row, 'marker name'), actor)
        else:
            signature = {'music': self._native_foley_signature, 'custom script': self._native_script_signature,
                         'dialogue': self._native_dialogue_signature}[name]
        shots = self.block(self.tag.root(), 'shots')
        snapshots = []
        for shot in shots:
            rows = self.block(shot, name)
            retained = []
            for index, row in enumerate(rows):
                value = tuple(signature(row))
                if skip_player_weapon_clones and value[0] == 0 and read_cinematic_player_weapon_clone(value[1], False):
                    continue
                retained.append((value, rows.snapshot(index)))
            snapshots.append(retained)
        return snapshots

    def _write_foley_row(self, element, signature):
        path, frame, stop = signature
        flags = element.field('flags')
        if flags is not None:
            flags.set_flag(self.FOLEY_STOP_FLAG, stop)
        elif stop:
            raise ValueError(f'{self.path}: stopping music is unavailable in this tag layout')
        self.set_reference(element, r'music\foley', path)
        self._write_value(element, 'frame', frame)

    def _write_reach_foley(self, shots, indices, music, locate_frame, settings, destination):
        authored_by_shot = defaultdict(dict)
        cleared_by_shot = defaultdict(dict)
        used = set()
        for event, frame_index in music.items():
            shot_index, frame = locate_frame(frame_index)
            if shot_index is None or shot_index not in indices:
                continue
            key = self.timeline_event_id(event.blender_event, self.FOLEY_EVENT_ID, used)
            used.add(key)
            if event.music is None:
                cleared_by_shot[shot_index][key] = self.foley_signature(
                    event.last_music, frame, event.stops_music_at_frame)
            else:
                authored_by_shot[shot_index][key] = self.foley_signature(event.music, frame, event.stops_music_at_frame)
        self._write_reach_timeline_cues(shots, indices, 'music', authored_by_shot, settings, destination,
                                        self.FOLEY_BASELINE, self.FOLEY_DESTINATIONS,
                                        self._write_foley_row, cleared_by_shot)

    def _write_reach_timeline_cues(self, shots, indices, block, authored_by_shot, settings, destination,
                                   import_prop, export_prop, write, cleared_by_shot=None, *, restore=None, emit=None):
        saved_export = settings.get(export_prop, {}).get(self._cinematic_destination_key())
        exported = json.loads(saved_export) if saved_export is not None else {}
        imported = json.loads(settings.get(import_prop, '{}'))
        baseline = exported.copy() if len(indices) < len(shots) else {}
        for index in indices:
            shot_key = str(index)
            authored = authored_by_shot[index]
            prior = exported.get(shot_key, imported.get(shot_key))
            rows = destination[index] if prior is not None and index < len(destination) else None
            prior = prior or {'authored': {}, 'rows': []}
            # A blend saved before its first export may still have an explicit path clear.
            if shot_key not in exported and cleared_by_shot and cleared_by_shot[index]:
                signatures = {signature for signature, _ in rows or ()}
                previous_clears = [(key, signature) for key, signature in cleared_by_shot[index].items()
                                   if key not in prior['authored'] and tuple(signature) in signatures]
                prior = prior | {'rows': prior['rows'] + previous_clears}
            output = self._merge_cue_rows(authored, authored, prior, rows,
                                          adopt_exact=shot_key not in exported,
                                          match_duplicates=block in {'effects', 'dialogue', 'object functions'})
            if emit is not None:
                emit(shots[index], output)
            else:
                self._write_cue_rows(shots[index], block, output, write)
            if restore is not None:
                native_rows = self.block(shots[index], block)
                for row, (_, signature, snapshot) in zip(native_rows, output):
                    if snapshot is not None:
                        restore(row, signature)
            baseline[shot_key] = self._cue_baseline(authored, output)
        if not hasattr(self, '_timeline_cue_settings'):
            self._timeline_cue_settings = {}
        self._timeline_cue_settings[export_prop] = settings, baseline
        self.tag_has_changes = True

    def _write_function_key(self, key, frame, value, ticks, clear):
        flags = key.field('flags')
        if flags is not None:
            flags.set_flag(self.FUNCTION_CLEAR_FLAG, clear)
        elif clear:
            raise ValueError(f'{self.path}: clearing object functions is unavailable in this tag layout')
        self._write_value(key, 'frame', frame)
        self._write_value(key, 'value', value)
        if key.field('interpolation time') is not None:
            self._write_value(key, 'interpolation time', ticks)

    def _write_reach_functions(self, shots, indices, events, locate_frame, settings, destination):
        actors = {self.value(row, 'name').casefold(): i
                  for i, row in enumerate(self.block(self.tag.root(), 'objects'))}
        authored = defaultdict(dict)
        used = set()
        for event, frame_index in events.items():
            shot, frame = locate_frame(frame_index)
            if shot not in indices:
                continue
            key = self.timeline_event_id(event.blender_event, self.FUNCTION_EVENT_ID, used)
            used.add(key)
            authored[shot][key] = self.function_signature(event, frame)

        def emit(shot, output):
            groups = self.block(shot, 'object functions')
            groups.clear()
            group_indices = {}
            for _, (actor, function, *values), snapshot in output:
                if actor and actor not in actors:
                    raise ExportCancelled(f'Cannot retain an object function bound to missing cinematic actor {actor!r}')
                identity = actor, function
                if identity not in group_indices:
                    group_indices[identity] = groups.add()
                    group = groups[group_indices[identity]]
                    self._write_value(group, 'object', actors.get(actor, -1))
                    self._write_value(group, 'function name', function)
                keys = self.block(groups[group_indices[identity]], 'keyframes')
                if snapshot is None:
                    self._write_function_key(keys[keys.add()], *values)
                else:
                    keys.paste(len(keys), snapshot)

        self._write_reach_timeline_cues(
            shots, indices, 'object functions', authored, settings, destination,
            self.FUNCTION_BASELINE, self.FUNCTION_DESTINATIONS, None, emit=emit)

    def write_timeline_events(self, music, function_keyframes, locate_frame, *, shot_indices=None,
                              foley_context=None, function_context=None):
        shots = self.block(self.tag.root(), 'shots')
        indices = range(len(shots)) if shot_indices is None else shot_indices
        for index in indices:
            shot = shots[index]
            if foley_context is None:
                self.block(shot, 'music').clear()
            functions = shot.field('object functions')
            if functions is not None and function_context is None:
                functions.as_block().clear()

        if foley_context is not None:
            self._write_reach_foley(shots, indices, music, locate_frame, *foley_context)
        else:
            for event, frame_index in music.items():
                shot_index, shot_frame = locate_frame(frame_index)
                if shot_index is None or shot_index not in indices:
                    continue
                block = self.block(shots[shot_index], 'music')
                self._write_foley_row(block[block.add()], (event.music, shot_frame, event.stops_music_at_frame))

        if function_context is not None:
            self._write_reach_functions(shots, indices, function_keyframes, locate_frame, *function_context)
            return
        object_indices = {
            self.value(element, 'name'): index
            for index, element in enumerate(self.block(self.tag.root(), 'objects'))
        }
        groups = {}
        for event, frame_index in function_keyframes.items():
            shot_index, shot_frame = locate_frame(frame_index)
            if shot_index is None or (shot_indices is not None and shot_index not in shot_indices):
                continue
            groups.setdefault(
                (shot_index, event.function_name, event.object), []).append(
                    (event, shot_frame))

        for (shot_index, function_name, object_name), keyframes in groups.items():
            block = self.block(shots[shot_index], 'object functions')
            element = block[block.add()]
            self._write_value(element, 'object', object_indices.get(object_name, -1))
            self._write_value(element, 'function name', function_name)
            keys = self.block(element, 'keyframes')
            for event, shot_frame in keyframes:
                self._write_function_key(keys[keys.add()], shot_frame, event.value,
                                         event.interpolation_time, event.clear_function)
        self.tag_has_changes = True

    def _write_timed_script_row(self, element, frame, text, *, use_maya_value=True, node_id=0, sequence_id=0):
        flags = element.field('flags')
        if flags is not None:
            flags.set_flag('use maya value', use_maya_value)
        self._write_value(element, 'frame', frame)
        self._write_script(element, 'script', text)
        node = element.field('node id')
        if node is not None:
            node.set(node_id)
            self.required_field(element, 'sequence id').set(sequence_id)

    def write_script_events(self, scripts, locate_frame, corinth, script_from_text, *, shot_indices=None,
                            script_context=None):
        shots = self.block(self.tag.root(), 'shots')
        indices = range(len(shots)) if shot_indices is None else shot_indices
        if script_context is not None:
            settings, destination = script_context
            authored = defaultdict(dict)
            used = set()
            for event, frame_index in scripts.items():
                shot_index, frame = locate_frame(frame_index)
                if shot_index not in indices:
                    continue
                text = script_from_text(corinth, event.script)
                if not text.strip():
                    continue
                source_id = self.timeline_event_id(event.blender_event, self.TIMED_SCRIPT_EVENT_ID,
                                                   () if event.generated_release else used)
                key = source_id + ':release' if event.generated_release else source_id
                used.add(key)
                authored[shot_index][key] = [frame, text]
            self._write_reach_timeline_cues(
                shots, indices, 'custom script', authored, settings, destination,
                self.TIMED_SCRIPT_BASELINE, self.TIMED_SCRIPT_DESTINATIONS,
                lambda row, signature: self._write_timed_script_row(row, *signature))
            return
        for shot_index in indices:
            self.block(shots[shot_index], 'custom script').clear()
        for event, frame_index in scripts.items():
            if not event.script:
                continue
            shot_index, shot_frame = locate_frame(frame_index)
            if shot_index is None or (shot_indices is not None and shot_index not in shot_indices):
                continue
            block = self.block(shots[shot_index], 'custom script')
            self._write_timed_script_row(block[block.add()], shot_frame, script_from_text(corinth, event.script),
                                         use_maya_value=event.use_maya_value, node_id=event.node_id,
                                         sequence_id=event.sequence_id)
        self.tag_has_changes = True

    def write_player_weapon_clones(self, clones, corinth, shot_indices):
        shots = self.block(self.tag.root(), 'shots')
        for index, scripts in clones.items():
            if index >= len(shots) or (shot_indices is not None and index not in shot_indices):
                continue
            block = self.block(shots[index], 'custom script')
            for row_index, script in enumerate(scripts):
                block.insert(row_index)
                self._write_timed_script_row(block[row_index], int(corinth), script)
            self.tag_has_changes = True

    def unselected_actor_rebindings(self, actors, shot_indices, block_name, actor_field, event_label):
        """Keep unselected events attached to the same actor after the object table is rebuilt."""
        if shot_indices is None:
            return ()
        root = self.tag.root()
        names = [self.value(row, 'name') or '' for row in self.block(root, 'objects')]
        old_names = {name.casefold() for name in names if name}
        current = {actor.name.casefold(): index for index, actor in enumerate(actors)}
        changes = []
        for shot_index, shot in enumerate(self.block(root, 'shots')):
            if shot_index in shot_indices:
                continue
            block = shot.field(block_name)
            if block is None:
                continue
            for index, event in enumerate(block.as_block()):
                previous = self.value(event, actor_field)
                if isinstance(previous, str):
                    # A named reference outside the object table does not need an index.
                    if previous.casefold() not in old_names:
                        continue
                    name = previous
                elif isinstance(previous, int) and 0 <= previous < len(names):
                    name = names[previous]
                else:
                    continue
                new = current.get(name.casefold())
                if new is None:
                    raise ExportCancelled(
                        f'Export all shots after removing or renaming {name!r}, used by {event_label} on shot {shot_index + 1}')
                if isinstance(previous, int) and new != previous:
                    changes.append((shot_index, index, new))
        return changes

    def rebind_unselected_actors(self, changes, block_name, actor_field):
        shots = self.block(self.tag.root(), 'shots')
        for shot_index, index, actor_index in changes:
            row = self.block(shots[shot_index], block_name)[index]
            self._write_value(row, actor_field, actor_index)

    def unselected_clip_rebindings(self, actors, shot_indices):
        if shot_indices is None:
            return []
        root = self.tag.root()
        old_names = [self.value(row, 'name') for row in self.block(root, 'objects')]
        current = {actor.name.casefold(): index for index, actor in enumerate(actors)}
        changes = []
        for shot_index, shot in enumerate(self.block(root, 'shots')):
            if shot_index in shot_indices:
                continue
            for clip_index, clip in enumerate(self.block(shot, 'clip')):
                for subject_index, subject in enumerate(self.block(clip, 'subject objects')):
                    previous = self.value(subject, 'index')
                    if not 0 <= previous < len(old_names):
                        continue
                    name = old_names[previous]
                    new = current.get(name.casefold())
                    if new is None:
                        raise ExportCancelled(f'Export all shots after removing or renaming {name!r}, used by a clipping plane on shot {shot_index + 1}')
                    if new != previous:
                        changes.append((shot_index, clip_index, subject_index, new))
        return changes

    def rebind_unselected_clips(self, changes):
        shots = self.block(self.tag.root(), 'shots')
        for shot_index, clip_index, subject_index, actor_index in changes:
            clip = self.block(shots[shot_index], 'clip')[clip_index]
            self._write_value(self.block(clip, 'subject objects')[subject_index], 'index', actor_index)

    @staticmethod
    def _effect_scale_identity(shot, frame, event):
        path = getattr(event.effect, 'RelativePathWithExtension', event.effect)
        return (shot, frame, str(path).replace('/', '\\').casefold(), event.state, event.looping,
                *((value or '').casefold() for value in (event.marker_parent, event.marker_name,
                                                         event.function_a, event.function_b)))

    def destination_effect_scales(self, shot_matches, shot_indices):
        if self.game != 'halo2a' or shot_matches is None:
            return None
        scales = defaultdict(list)
        if any(index is not None for index in shot_matches):
            previous = self.effect_shots()
            for shot, match in enumerate(shot_matches):
                if match is None or match >= len(previous) or (shot_indices is not None and shot not in shot_indices):
                    continue
                for event in previous[match]:
                    identity = self._effect_scale_identity(shot, event.frame, event)
                    scales[identity].append(event.size_scale)
        return scales

    def _effect_sizes(self, located, previous_scales):
        destination = self._cinematic_destination_key()
        identities = {event: self._effect_scale_identity(shot, frame, event) for event, shot, frame in located}
        counts = Counter(identities.values())
        sizes = {}
        self._effect_scale_settings = []
        for event, identity in identities.items():
            authored = event.size_scale
            sizes[event] = authored
            blender = getattr(event, 'blender_event', None)
            if blender is None:
                continue
            exports = blender.get(self.EFFECT_SCALE_DESTINATIONS, {})
            baseline = exports.get(destination, blender.get(self.EFFECT_SCALE_BASELINE))
            edited = authored != baseline if baseline is not None else blender.is_property_set('effect_size_scale')
            candidates = previous_scales.get(identity, ())
            # Coincident effects with different scales cannot be identified by timing and binding.
            if not edited and len(candidates) == counts[identity] and len(set(candidates)) == 1:
                sizes[event] = candidates[0]
            self._effect_scale_settings.append((blender, authored))
        return sizes

    def _write_reach_effects(self, shots, indices, effects, locate_frame, settings, destination):
        actors = {self.value(row, 'name').casefold(): i
                  for i, row in enumerate(self.block(self.tag.root(), 'objects'))}
        authored = defaultdict(dict)
        cleared = defaultdict(dict)
        used = set()
        for event, frame_index in effects.items():
            shot, frame = locate_frame(frame_index)
            if shot not in indices:
                continue
            key = self.timeline_event_id(event.blender_event, self.TIMED_EFFECT_EVENT_ID, used)
            used.add(key)
            if event.effect is None:
                cleared[shot][key] = self.effect_signature(
                    event.last_effect, frame, event.marker_name, event.marker_parent)
            else:
                authored[shot][key] = self.effect_signature(
                    event.effect, frame, event.marker_name, event.marker_parent)

        def restore(row, signature):
            actor = signature[3]
            if actor and actor not in actors:
                raise ExportCancelled(f'Cannot retain an effect bound to missing cinematic actor {actor!r}')
            self._write_value(row, 'marker parent', actors.get(actor, -1))

        def write(row, signature):
            frame, path, marker, _ = signature
            row.field('flags').set_flag('use maya value', True)
            self.set_reference(row, 'effect', path)
            self._write_value(row, 'frame', frame)
            self._write_value(row, 'marker name', marker)
            restore(row, signature)

        self._write_reach_timeline_cues(
            shots, indices, 'effects', authored, settings, destination,
            self.TIMED_EFFECT_BASELINE, self.TIMED_EFFECT_DESTINATIONS, write, cleared, restore=restore)

    def _write_dialogue_row(self, row, signature):
        frame, primary, female, *values = signature
        self.set_reference(row, 'dialogue', primary or None)
        if row.field('female dialogue') is not None:
            self.set_reference(row, 'female dialogue', female or None)
        self._write_value(row, 'frame', frame)
        for name, value in zip(self.DIALOGUE_VALUES, values):
            if row.field(name) is not None:
                self._write_value(row, name, value)

    def _write_reach_dialogue(self, shots, indices, dialogue, locate_frame, settings, destination):
        authored = defaultdict(dict)
        used = set()
        for event, frame_index in dialogue.items():
            shot, frame = locate_frame(frame_index)
            if shot not in indices:
                continue
            key = self.timeline_event_id(event.blender_event, self.DIALOGUE_EVENT_ID, used)
            used.add(key)
            authored[shot][key] = self.dialogue_signature(event, frame)
        self._write_reach_timeline_cues(
            shots, indices, 'dialogue', authored, settings, destination,
            self.DIALOGUE_BASELINE, self.DIALOGUE_DESTINATIONS, self._write_dialogue_row)

    def write_content_events(self, dialogue, effects, locate_frame, *, shot_indices=None, previous_scales=None,
                             effect_context=None, dialogue_context=None):
        shots = self.block(self.tag.root(), 'shots')
        indices = range(len(shots)) if shot_indices is None else shot_indices
        for index in indices:
            shot = shots[index]
            if dialogue_context is None:
                self.block(shot, 'dialogue').clear()
            if effect_context is None:
                self.block(shot, 'effects').clear()

        if dialogue_context is not None:
            self._write_reach_dialogue(shots, indices, dialogue, locate_frame, *dialogue_context)
        else:
            for event, frame_index in dialogue.items():
                shot_index, shot_frame = locate_frame(frame_index)
                if shot_index not in indices:
                    continue
                block = self.block(shots[shot_index], 'dialogue')
                self._write_dialogue_row(block[block.add()], self.dialogue_signature(event, shot_frame, normalize=False))

        if effect_context is not None:
            self._write_reach_effects(shots, indices, effects, locate_frame, *effect_context)
            return
        object_indices = {
            self.value(element, 'name'): index
            for index, element in enumerate(self.block(self.tag.root(), 'objects'))
        }
        located = []
        for event, frame_index in effects.items():
            shot_index, shot_frame = locate_frame(frame_index)
            if shot_index is None or (shot_indices is not None and shot_index not in shot_indices):
                continue
            located.append((event, shot_index, shot_frame))
        sizes = self._effect_sizes(located, previous_scales) if previous_scales is not None else {}
        for event, shot_index, shot_frame in located:
            block = self.block(shots[shot_index], 'effects')
            element = block[block.add()]
            flags = element.field('flags')
            if flags is not None:
                flags.set_flag('use maya value', event.use_maya_value)
                if 'looping' in flags.options().names:
                    flags.set_flag('looping', event.looping)
            self.set_reference(element, 'effect', event.effect)
            for name, value in (
                    ('frame', shot_frame), ('marker name', event.marker_name),
                    ('marker parent', object_indices.get(event.marker_parent, -1)),
                    ('size scale', sizes.get(event, event.size_scale)), ('state', event.state),
                    ('function a', event.function_a), ('function b', event.function_b),
                    ('node id', event.node_id), ('sequence id', event.sequence_id)):
                if element.field(name) is not None:
                    if name == 'marker parent' and element.field(name).type_name == 'string id':
                        value = event.marker_parent
                    self._write_value(element, name, value)
        self.tag_has_changes = True

    def write_lighting_events(self, assignments):
        shots = self.block(self.tag.root(), 'shots')
        for shot in shots:
            lighting = shot.field('lighting')
            if lighting is not None:
                lighting.as_block().clear()
        for shot_index, subject, lighting, marker, persist in assignments:
            if not 0 <= shot_index < len(shots):
                raise ValueError(f'{self.path}: lighting assignment has invalid shot {shot_index}')
            block = self.block(shots[shot_index], 'lighting')
            element = block[block.add()]
            flags = element.field('flags')
            if flags is None:
                if persist:
                    raise ValueError(
                        f'{self.path}: persistent lighting is unavailable in this tag layout')
            else:
                flags.set_flag('persists across shots', persist)
            self.set_reference(element, 'lighting', lighting)
            self._write_value(element, 'subject', subject)
            self._write_value(element, 'marker', marker)
        self.tag_has_changes = True


    def scene_metadata(self):
        root = self.tag.root()
        lights = root.field('lights')
        references = []
        for element in lights.as_block() if lights is not None else ():
            reference = self.reference(element, 'structure lighting info')
            if reference is not None:
                references.append(reference)
        return SimpleNamespace(anchor=self.value(root, 'anchor'), lights=references)

    def _read_shot_flags(self, element, name, shot_count):
        flags = element.field(name)
        if flags is not None and flags.type_name == 'long block flags':
            mask = flags.value & 0xffffffff
            return [i for i in range(min(shot_count, 32)) if mask & (1 << i)]
        if flags is not None and flags.type_name == 'array':
            result = []
            for chunk_index, chunk in enumerate(flags.as_array()):
                mask = self.value(chunk, 'shot flag data') & 0xffffffff
                result.extend(chunk_index * 32 + bit for bit in range(32)
                              if chunk_index * 32 + bit < shot_count and mask & (1 << bit))
            return result
        return None

    def object_records(self):
        records = []
        shot_count = len(self.block(self.tag.root(), 'shots'))
        for index, element in enumerate(self.block(self.tag.root(), 'objects')):
            active_shots = self._read_shot_flags(element, 'shots active flags', shot_count)
            attachments = []
            attachment_field = element.field('attachments')
            for attachment in attachment_field.as_block() if attachment_field is not None else ():
                attachment_flags = attachment.field('flags')
                attachments.append(SimpleNamespace(
                    name=self.value(attachment, 'attachment object name'),
                    parent_marker=self.value(attachment, 'object marker name'),
                    child_marker=self.value(attachment, 'attachment marker name'),
                    object_type=self.reference(attachment, 'attachment type'),
                    invisible=attachment_flags.get_flag('invisible') if attachment_flags is not None else False))
            object_flags = element.field('flags')
            actor_settings = {}
            for flag, prop in (
                    ('Effect Object', 'effect_object'), ('No Lightmap Shadow', 'no_lightmap_shadow'),
                    ('Apply Player Customization', 'apply_player_customization'),
                    ('Use Master Chief player appearance', 'apply_player_customization'),
                    ('Apply First Person Player Customization', 'apply_first_person_player_customization'),
                    ('I will animate the English lipsync manually', 'english_lipsync_manual')):
                if object_flags is not None and flag in object_flags.options().names:
                    actor_settings[prop] = object_flags.get_flag(flag)
            if (self.game == 'halo2a' and object_flags is not None
                    and 'Preload Textures' in object_flags.options().names):
                actor_settings['preload_textures'] = object_flags.get_flag('Preload Textures')
            actor_settings['object_source'] = ('CREATE_ANEW' if object_flags is not None
                and 'Placed Manually in Sapien' in object_flags.options().names
                and object_flags.get_flag('Placed Manually in Sapien') else 'CREATE')
            if (object_flags is not None and 'Object Comes From Game' in object_flags.options().names
                    and object_flags.get_flag('Object Comes From Game')):
                actor_settings['object_source'] = 'USE'
            overrides = element.field('override creation flags')
            if overrides is not None:
                for player_index, flag in enumerate(('single player', '2 player co-op', '3 player co-op', '4 player co-op'), 1):
                    actor_settings[f'override_{player_index}_player'] = not overrides.get_flag(flag)
            condition = element.field("custom don't create condition")
            if condition is not None:
                actor_settings['override_script'] = bytes(self.value(condition.as_struct(), 'script')).rstrip(b'\x00').decode('utf-8-sig')
            records.append(SimpleNamespace(index=index, name=self.value(element, 'name'),
                settings=actor_settings,
                identifier=self.value(element, 'identifier') if element.field('identifier') is not None else '',
                attachments=attachments,
                placed_manually=object_flags.get_flag('Placed Manually in Sapien')
                    if object_flags is not None and 'Placed Manually in Sapien' in object_flags.options().names else False,
                active_shots=active_shots,
                shadow_shots=self._read_shot_flags(element, 'lightmap shadow flags', shot_count),
                high_res_shots=(self._read_shot_flags(element, 'high res flags', shot_count)
                                if self.game == 'halo2a' else None),
                variant=self.value(element, 'variant name') if element.field('variant name') is not None else '',
                graph=self.reference(element, 'model animation graph') if element.field('model animation graph') is not None else None,
                object_type=self.reference(element, 'object type') if element.field('object type') is not None else None))
        return records

    def script_shots(self):
        shots = []
        for shot in self.block(self.tag.root(), 'shots'):
            records = []
            for element in self.block(shot, 'custom script'):
                script = self.required_field(element, 'script').as_struct()
                raw = bytes(self.value(script, 'script'))
                text = raw.rstrip(b'\x00').decode('utf-8-sig')
                flags = element.field('flags')
                records.append(SimpleNamespace(script=text, frame=self.value(element, 'frame'),
                    use_maya_value=flags.get_flag('use maya value') if flags is not None else False,
                    node_id=self.value(element, 'node id') if element.field('node id') is not None else 0,
                    sequence_id=self.value(element, 'sequence id') if element.field('sequence id') is not None else 0))
            shots.append(records)
        return shots


    def lighting_shots(self):
        object_count = len(self.block(self.tag.root(), 'objects'))
        shots = []
        for shot in self.block(self.tag.root(), 'shots'):
            records = []
            lighting_field = shot.field('lighting')
            for element in (() if lighting_field is None else self.block(shot, 'lighting')):
                reference = self.reference(element, 'lighting')
                subject = self.value(element, 'subject')
                if reference is None or not 0 <= subject < object_count:
                    continue
                flags = element.field('flags')
                records.append(SimpleNamespace(lighting=reference, subject=subject,
                    marker=self.value(element, 'marker'),
                    persist=flags.get_flag('persists across shots') if flags is not None else False))
            shots.append(records)
        return shots

    def _read_user_constraint(self, element):
        angles = self.value(element, 'maximum look angles')
        angles = (angles.top, angles.left, angles.bottom, angles.right)
        friction = self.value(element, 'frictional force')
        if not all(isfinite(v) for v in (*angles, friction)):
            raise ValueError('Non-finite cinematic user-input constraint')
        return SimpleNamespace(frame=self.value(element, 'frame'),
                               ticks=self.value(element, 'ticks'), maximum_look_angles=angles,
                               frictional_force=friction)

    def user_constraint_shots(self):
        shots = []
        for shot in self.block(self.tag.root(), 'shots'):
            block = shot.field('user input constraints')
            shots.append([self._read_user_constraint(element) for element in block.as_block()]
                         if block is not None else [])
        return shots

    def _read_screen_effect(self, element):
        flags = element.field('flags')
        return SimpleNamespace(
            screen_effect=self.reference(element, 'screen effect'),
            frame=self.value(element, 'frame'),
            stop_frame=self.value(element, 'stop frame'),
            persist_entire_shot=flags.get_flag('Persist Entire Shot') if flags is not None else False,
        )

    def screen_effect_shots(self):
        shots = []
        for shot in self.block(self.tag.root(), 'shots'):
            records = []
            block = shot.field('screen effects')
            for element in block.as_block() if block is not None else ():
                effect = self._read_screen_effect(element)
                if effect.screen_effect is not None:
                    records.append(effect)
            shots.append(records)
        return shots

    def texture_movie_shots(self):
        return [[cue for row in self.block(shot, 'texture movies')
                 if (cue := self._texture_movie_signature(row))[0] or cue[2]]
                for shot in self.block(self.tag.root(), 'shots')]

    def clip_plane_shots(self):
        root = self.tag.root()
        actors = [self.value(row, 'name') for row in self.block(root, 'objects')]
        return [[self._clip_plane_signature(row, actors) for row in self.block(shot, 'clip')]
                if shot.field('clip') is not None else []
                for shot in self.block(root, 'shots')]

    def object_function_shots(self):
        objects = [self.value(e, 'name') for e in self.block(self.tag.root(), 'objects')]
        preserve_same_frame = self.game in {'reach', 'halo2a'}
        shots = []
        for shot in self.block(self.tag.root(), 'shots'):
            records = []
            function_field = shot.field('object functions')
            for element in (() if function_field is None else self.block(shot, 'object functions')):
                index = self.value(element, 'object')
                name = objects[index] if 0 <= index < len(objects) else ''
                function = self.value(element, 'function name')
                keyframes = {}
                for key in self.block(element, 'keyframes'):
                    frame = self.value(key, 'frame')
                    value = self.value(key, 'value')
                    if not isfinite(value):
                        raise ValueError('Non-finite cinematic object-function value')
                    record = SimpleNamespace(object=name, function_name=function,
                        frame=frame, value=value, interpolation_time=self.value(key, 'interpolation time'),
                        clear_function=self.required_field(key, 'flags').get_flag(
                            'clear function (Value and Interpolation time are unused)'))
                    if preserve_same_frame:
                        records.append(record)
                    else:
                        keyframes[frame] = record
                records.extend(keyframes.values())
            shots.append(records)
        return shots

    def music_shots(self):
        shots = []
        for shot in self.block(self.tag.root(), 'shots'):
            records = []
            for element in self.block(shot, 'music'):
                music = self.reference(element, r'music\foley')
                if music is None:
                    continue
                records.append(SimpleNamespace(music=music, frame=self.value(element, 'frame'),
                    stops_music_at_frame=self.required_field(element, 'flags').get_flag(
                        'Stop Music At Frame (rather than starting it)')))
            shots.append(records)
        return shots

    def effect_shots(self):
        objects = [self.value(e, 'name') for e in self.block(self.tag.root(), 'objects')]
        shots = []
        for shot in self.block(self.tag.root(), 'shots'):
            records = []
            for element in self.block(shot, 'effects'):
                effect = self.reference(element, 'effect')
                if effect is None:
                    continue
                parent = self.value(element, 'marker parent')
                flags = element.field('flags')
                later = element.field('state') is not None
                state = self.value(element, 'state') if later else 0
                if isinstance(state, str):
                    state = {'start': 0, 'stop': 1, 'kill': 2}[state]
                scale = self.value(element, 'size scale') if later else 1.0
                if not isfinite(scale):
                    raise ValueError('Non-finite cinematic effect scale')
                records.append(SimpleNamespace(effect=effect, frame=self.value(element, 'frame'),
                    marker_name=self.value(element, 'marker name'),
                    marker_parent=objects[parent] if 0 <= parent < len(objects) else '',
                    use_maya_value=flags.get_flag('use maya value') if flags is not None else False,
                    looping=flags.get_flag('looping') if later else False, state=state, size_scale=scale,
                    function_a=self.value(element, 'function a') if later else '',
                    function_b=self.value(element, 'function b') if later else '',
                    node_id=self.value(element, 'node id') if element.field('node id') is not None else 0,
                    sequence_id=self.value(element, 'sequence id') if element.field('sequence id') is not None else 0))
            shots.append(records)
        return shots

    def dialogue_shots(self):
        shots = []
        for shot in self.block(self.tag.root(), 'shots'):
            records = []
            for element in self.block(shot, 'dialogue'):
                scale = self.value(element, 'scale')
                if not isfinite(scale):
                    raise ValueError('Non-finite cinematic dialogue scale')
                records.append(SimpleNamespace(
                    dialogue=self.reference(element, 'dialogue'),
                    female_dialogue=self.reference(element, 'female dialogue') if element.field('female dialogue') is not None else None,
                    frame=self.value(element, 'frame'), scale=scale,
                    actor=self.value(element, 'lipsync actor'),
                    default_sound_effect=self.value(element, 'default sound effect'),
                    subtitle=self.value(element, 'subtitle'),
                    female_subtitle=self.value(element, 'female subtitle') if element.field('female subtitle') is not None else '',
                    character=self.value(element, 'character') if element.field('character') is not None else ''))
            shots.append(records)
        return shots

    def camera_shots(self):
        shots = []
        for shot_index, shot in enumerate(self.block(self.tag.root(), 'shots')):
            frames = []
            for frame in self.block(shot, 'frame data'):
                camera = self.required_field(frame, 'camera frame').as_struct()
                dynamic = camera.field('dynamic data')
                constant = camera.field('constant data')
                dynamic = dynamic.as_struct() if dynamic is not None else camera
                constant = constant.as_struct() if constant is not None else camera
                position = tuple(self.value(dynamic, 'camera position').to_array())
                forward = tuple(self.value(dynamic, 'camera forward').to_array())
                up = tuple(self.value(dynamic, 'camera up').to_array())
                lens = self.value(constant, 'focal length')
                fov_field = constant.field('horizontal field of view')
                aperture_field = constant.field('horizontal film aperture')
                if (not all(isfinite(v) for v in (*position, *forward, *up, lens)) or
                        (lens <= 0 and self.game not in {'halo3', 'halo3odst'})):
                    raise ValueError(f'Cinematic shot {shot_index}: invalid camera values')
                cross = tuple(forward[(i+1)%3]*up[(i+2)%3] - forward[(i+2)%3]*up[(i+1)%3] for i in range(3))
                if not any(cross):
                    raise ValueError(f'Cinematic shot {shot_index}: degenerate camera axes')
                dof = {}
                for key in ('depth of field', 'near focal plane distance', 'far focal plane distance',
                            'focal depth', 'blur amount', 'near focal depth', 'far focal depth',
                            'near blur amount', 'far blur amount'):
                    field = constant.field(key) or dynamic.field(key)
                    if field is not None:
                        dof['enabled' if key == 'depth of field' else key.replace(' ', '_')] = field.value
                frames.append(SimpleNamespace(position=position, forward=forward, up=up, lens=lens,
                    dof=dof,
                    horizontal_fov=fov_field.value if fov_field is not None else None,
                    film_aperture=aperture_field.value if aperture_field is not None else None))
            if not frames:
                raise ValueError(f'Cinematic shot {shot_index}: no camera frames')
            shots.append(frames)
        return shots


class CinematicSceneDataTag(BlenderTag, CinematicCameraDocument):
    tag_ext = 'cinematic_scene_data'
