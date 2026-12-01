from hashlib import blake2s
from pathlib import Path

from .cinematic_script import encode_script_data, script_from_text

from .cinematic import CinematicSceneDataTag

from .cinematic_scene import NativeCinematicSceneTag
from .backend import TagDocument
from .cinematic_import import CinematicImportDocument
from .blender import BlenderTag

from .. import utils

CINEMATIC_TAG_NAME_MAX_LENGTH = 25


class CinematicScenarioDocument(TagDocument):
    """The scenario fields changed as part of a cinematic export."""

    def _set_value(self, element, name, value):
        self.required_field(element, name).set(value)
        self.tag_has_changes = True

    def _set_indexed_flag(self, element, name, index, enabled=True):
        field = self.required_field(element, name)
        if not 0 <= index < 32:
            raise IndexError(f'{self.path}: {name!r} cannot represent bit {index}')
        value = int(field.value)
        field.set(value | (1 << index) if enabled else value & ~(1 << index))
        self.tag_has_changes = True

    def _enable_all_flags(self, element, name, count):
        if not 0 <= count <= 32:
            raise ValueError(f'{self.path}: {name!r} cannot represent {count} entries')
        field = self.required_field(element, name)
        field.set((1 << count) - 1)
        self.tag_has_changes = True

    def link_cinematic(self, cinematic, zone_set='cinematic'):
        if not zone_set or not zone_set.strip():
            zone_set = 'cinematic'
        root = self.tag.root()
        cinematics = self.block(root, 'cinematics')
        cinematic_index = None
        target = cinematic.RelativePathWithExtension.casefold()
        for index in range(len(cinematics)):
            reference = self.reference(cinematics[index], 'name')
            if reference is not None and reference.RelativePathWithExtension.casefold() == target:
                cinematic_index = index
                break
        if cinematic_index is None:
            cinematic_index = cinematics.add()
            cinematics = self.block(root, 'cinematics')
            self.set_reference(cinematics[cinematic_index], 'name', cinematic)

        zone_sets = self.block(root, 'zone sets')
        zone_set_index = None
        for index in range(len(zone_sets)):
            if self.value(zone_sets[index], 'name') == zone_set:
                zone_set_index = index
                break
        if zone_set_index is None:
            zone_set_index = zone_sets.add()
            zone_sets = self.block(root, 'zone sets')
            element = zone_sets[zone_set_index]
            self._set_value(element, 'name', zone_set)
            self._enable_all_flags(element, 'bsp zone flags', len(self.block(root, 'structure bsps')))
            if element.field('structure design zone flags') is not None:
                self._enable_all_flags(element, 'structure design zone flags', len(self.block(root, 'structure designs')))
        # Older H3 scenarios have no per-zone cinematic mask. The cinematic's
        # scenario/zone-set reference still links it to the zone created above.
        if zone_sets[zone_set_index].field('cinematic zones') is not None:
            self._set_indexed_flag(zone_sets[zone_set_index], 'cinematic zones', cinematic_index)
        return zone_set_index

    def update_anchors(self, cinematic_scenes, corinth):
        # H3/ODST/Reach cutscene flags only store yaw and pitch. Silently
        # dropping roll changes the camera and actor placement in the engine.
        for scene in cinematic_scenes:
            if not corinth and abs(scene.anchor_ypr[2]) > 0.0001:
                raise ValueError(f'{scene.anchor_name}: this game cannot represent anchor roll; use a yaw/pitch placement')
        root = self.tag.root()
        flags = self.block(root, 'cutscene flags')
        by_name = {scene.anchor_name: scene for scene in cinematic_scenes}
        indices = {}
        for index in range(len(flags)):
            name = self.value(flags[index], 'name')
            if name in by_name:
                indices[name] = index
        for name, scene in by_name.items():
            index = indices.get(name)
            if index is None:
                index = flags.add()
                flags = self.block(root, 'cutscene flags')
            element = flags[index]
            self._set_value(element, 'name', name)
            position = self.required_field(element, 'position')
            position.set(type(position.value)(*scene.anchor_location))
            facing = self.required_field(element, 'facing')
            angles = scene.anchor_ypr if corinth else scene.anchor_ypr[:2]
            facing.set(type(facing.value)(*angles))
            self.tag_has_changes = True

    def remove_generated_script(self):
        root = self.tag.root()
        source_files = self.block(root, 'source files')
        for index in range(len(source_files)):
            if self.value(source_files[index], 'name') == 'auto_generated_cinematic_script':
                source_files.delete(index)
                self.tag_has_changes = True
                return

    def update_cinematic_resource(self):
        """Schedule synchronization with the main scenario's successful save."""
        self.tag_has_changes = True

    def scenario_type(self):
        return self.value(self.tag.root(), 'type')


class CinematicTag(BlenderTag, TagDocument):
    tag_ext = 'cinematic'
    TRANSITION_BASELINE = 'foundry_cinematic_transition_selection'
    EASING_BASELINES = 'foundry_cinematic_easing'
    ROOT_METADATA_BASELINES = 'foundry_cinematic_root_metadata'
    PLAYBACK_BASELINE = 'foundry_cinematic_playback_settings'
    PLAYBACK_FILENAME = 'cinematic_bink_movie_on_disc'
    BINK_REFERENCE_BASELINES = 'foundry_cinematic_bink_references'
    PLAYBACK_FLAGS = {
        'Outro': 'cinematic_outro',
        'Extra Memory Bink': 'cinematic_extra_memory_bink',
        'Opaque Bink': 'cinematic_opaque_bink',
        "Don't Stretch Bink": 'cinematic_dont_stretch_bink',
        "Don't Force Hologram Render": 'cinematic_dont_force_hologram_render',
    }
    ROOT_SCRIPTS = {
        'header': 'cinematic_header',
        'footer': 'cinematic_footer',
        'early exit': 'cinematic_skip_footer',
    }

    def __init__(self, path='', **kwargs):
        kwargs.setdefault('tag_must_exist', False)
        super().__init__(path, **kwargs)

    def _set_value(self, element, name, value):
        self.required_field(element, name).set(value)
        self.tag_has_changes = True

    def _set_script(self, root, name, text):
        script_struct = self.required_field(root, name).as_struct()
        if script_struct is None:
            raise ValueError(f'{self.path}: {name!r} is not a structure')
        self._set_value(script_struct, 'script', encode_script_data(text))

    def save(self):
        super().save()
        pending = getattr(self, '_transition_selection', None)
        if pending is not None:
            settings, selection = pending
            # Commit Blender's selection only after the native document saves.
            settings.cinematic_transition_settings = selection
            settings[self.TRANSITION_BASELINE] = selection
            self._transition_selection = None
        playback = getattr(self, '_playback_settings', None)
        if playback is not None:
            settings, baseline = playback
            settings[self.PLAYBACK_BASELINE] = baseline
            self._playback_settings = None
        bink = getattr(self, '_bink_reference_baselines', None)
        if bink is not None:
            settings, baselines = bink
            settings[self.BINK_REFERENCE_BASELINES] = baselines
            self._bink_reference_baselines = None
        pending_fields = getattr(self, '_reach_field_baselines', {})
        for baseline_key, (settings, baselines) in pending_fields.items():
            settings[baseline_key] = baselines
        pending_fields.clear()

    def _reach_field_changes(self, settings, baseline_key, fields):
        """Compare Blender values with the baseline for this destination."""
        baselines = {key: dict(fields.items()) for key, fields in
                     settings.get(baseline_key, {}).items()}
        key = blake2s(self.path.casefold().encode('utf-8'), digest_size=16).hexdigest()
        previous = baselines.get(key, baselines.get('imported', {}))
        changed = {}
        for field, (value, *props) in fields.items():
            edited = (value != previous[field] if field in previous
                      else any(settings.is_property_set(prop) for prop in props))
            if self.tag_is_new or edited:
                changed[field] = value
        if changed:
            if not hasattr(self, '_reach_field_baselines'):
                self._reach_field_baselines = {}
            self._reach_field_baselines[baseline_key] = settings, baselines | {key: previous | changed}
        return changed

    def _write_easing(self, root, settings):
        fields = {}
        for direction in ('in', 'out'):
            prop = f'cinematic_easing_{direction}_time'
            fields[direction] = getattr(settings, prop), prop
        for direction, value in self._reach_field_changes(settings, self.EASING_BASELINES, fields).items():
            self._set_value(root, f'easing {direction} time', value)

    def _root_scripts(self, settings):
        return {name: script_from_text(self.corinth, getattr(settings, prop), getattr(settings, prop + '_text'),
                                       getattr(settings, prop + '_use_text'))
                for name, prop in self.ROOT_SCRIPTS.items()}

    def _write_reach_root_metadata(self, root, settings, channel, scripts):
        fields = {
            'channel type': (channel, 'cinematic_channel_type'),
            'Outro': (settings.cinematic_outro, 'cinematic_outro'),
        }
        fields.update({name: (scripts[name], prop, prop + '_text', prop + '_use_text')
                       for name, prop in self.ROOT_SCRIPTS.items()})
        for field, value in self._reach_field_changes(settings, self.ROOT_METADATA_BASELINES, fields).items():
            if field == 'channel type':
                self._set_value(root, field, value)
            elif field == 'Outro':
                self.required_field(root, 'flags').set_flag(field, value)
                self.tag_has_changes = True
            else:
                self._set_script(root, field, value)

    def _write_bink_reference(self, root, settings):
        selection = settings.cinematic_bink_movie.strip()
        if selection:
            selection = str(Path(utils.relative_path(selection)).with_suffix('.bink'))
        baselines = dict(settings.get(self.BINK_REFERENCE_BASELINES, {}).items())
        key = blake2s(self.path.casefold().encode('utf-8'), digest_size=16).hexdigest()
        previous = baselines.get(key, baselines.get('imported'))
        edited = (selection.casefold() != previous.casefold() if previous is not None
                  else settings.is_property_set('cinematic_bink_movie'))
        if self.tag_is_new or edited:
            self.set_reference(root, 'bink movie', selection or None)
            self._bink_reference_baselines = settings, baselines | {key: selection}

    def _write_playback_settings(self, root, settings):
        baseline = dict(settings.get(self.PLAYBACK_BASELINE, {}).items())
        changed = {}
        for prop in (*self.PLAYBACK_FLAGS.values(), self.PLAYBACK_FILENAME):
            value = getattr(settings, prop)
            edited = value != baseline[prop] if prop in baseline else settings.is_property_set(prop)
            if self.tag_is_new or edited:
                changed[prop] = value

        flags = self.required_field(root, 'flags')
        for name, prop in self.PLAYBACK_FLAGS.items():
            if prop in changed:
                flags.set_flag(name, changed[prop])
                self.tag_has_changes = True
        if self.PLAYBACK_FILENAME in changed:
            self._set_value(root, 'bink movie on disc', changed[self.PLAYBACK_FILENAME])

        if changed:
            # Keep the baseline for untouched fields even if the destination differs.
            self._playback_settings = settings, baseline | changed

    def _write_transition_selection(self, settings):
        selection = settings.cinematic_transition_settings.strip()
        if selection:
            selection = str(Path(utils.relative_path(selection)).with_suffix('.cinematic_transition'))
        baseline = settings.get(self.TRANSITION_BASELINE)
        if baseline is not None and baseline:
            baseline = str(Path(utils.relative_path(baseline)).with_suffix('.cinematic_transition'))
        explicit = settings.is_property_set('cinematic_transition_settings')
        root = self.tag.root()
        unchanged = baseline is not None and Path(selection) == Path(baseline)
        if not self.tag_is_new and (unchanged or baseline is None and not explicit):
            # An unchanged Blender selection must not replace destination edits,
            # including a cleared reference. Reflect that selection after save.
            reference = self.reference(root, 'transition settings')
            selection = reference.RelativePathWithExtension if reference is not None else ''
        elif selection or not explicit:
            transition = selection or Path(self.tag_path.RelativePath).with_suffix('.cinematic_transition')
            with TagDocument(transition, tags_root=self.tags_dir, game=self.game,
                             extension='cinematic_transition', must_exist=False) as document:
                reference = document.reference_from_path(document.path)
                self.set_reference(root, 'transition settings', reference)
                selection = reference.RelativePathWithExtension
        else:
            self.set_reference(root, 'transition settings', None)
        self._transition_selection = settings, selection
    
    def create(self, name: str, cinematic_scenes, scenario_path: Path | None = None, zone_set: str = "cinematic", scene_nwo=None, *, preserve_unexported_scenes=False):
        scene_nwo = scene_nwo or self.scene_nwo
        root = self.tag.root()
        settings = self.required_field(root, 'scenario and zone set').as_struct()
        if settings is None:
            raise ValueError(f'{self.path}: scenario and zone set is not a structure')
        self._set_value(root, 'name', name[:CINEMATIC_TAG_NAME_MAX_LENGTH])
        
        # Add Cinematic Settings
        channel_type_value = int(scene_nwo.cinematic_channel_type)
        if not self.corinth:
            channel_type_value = min(4, channel_type_value)
        if self.game == 'reach':
            self._write_easing(root, scene_nwo)
        else:
            self._set_value(root, 'channel type', channel_type_value)
            self._set_value(root, 'easing in time', scene_nwo.cinematic_easing_in_time)
            self._set_value(root, 'easing out time', scene_nwo.cinematic_easing_out_time)
        if self.game in {'halo3', 'halo3odst'}:
            for direction in ('in', 'out'):
                color = self.required_field(root, f'fade {direction} color')
                color.set(type(color.value)(*getattr(scene_nwo, f'cinematic_fade_{direction}_color')))
                fade_frames = round(getattr(scene_nwo, f'cinematic_fade_{direction}_time') * 30)
                self._set_value(root, f'fade {direction} time', fade_frames)
        elif self.game in {'reach', 'halo2a'}:
            self._write_transition_selection(scene_nwo)
        else:
            if scene_nwo.cinematic_transition_settings.strip():
                transition = Path(utils.relative_path(scene_nwo.cinematic_transition_settings)).with_suffix(".cinematic_transition")
            else:
                transition = Path(self.tag_path.RelativePath).with_suffix(".cinematic_transition")
            with TagDocument(transition, tags_root=self.tags_dir, game=self.game,
                             extension='cinematic_transition', must_exist=False) as trans:
                transition_reference = trans.reference_from_path(trans.path)
                self.set_reference(root, 'transition settings', transition_reference)
                if not scene_nwo.cinematic_transition_settings.strip():
                    scene_nwo.cinematic_transition_settings = transition_reference.RelativePathWithExtension
            
        if self.game in {'reach', 'halo2a'}:
            self._write_bink_reference(root, scene_nwo)
        elif scene_nwo.cinematic_bink_movie.strip():
            b_path = Path(utils.relative_path(scene_nwo.cinematic_bink_movie)).with_suffix(".bink")
            self.set_reference(root, 'bink movie', b_path)
            
        if self.game == 'halo2a':
            self._write_playback_settings(root, scene_nwo)
        elif self.game != 'reach':
            flags = root.field('flags')
            if self.corinth:
                for name, prop in self.PLAYBACK_FLAGS.items():
                    flags.set_flag(name, getattr(scene_nwo, prop))
                self._set_value(root, 'bink movie on disc', scene_nwo.cinematic_bink_movie_on_disc)
            elif flags is not None:
                flags.set_flag("Outro", scene_nwo.cinematic_outro)
            elif scene_nwo.cinematic_outro:
                raise ValueError(f'{self.path}: outro is unavailable in this tag layout')

        scripts = self._root_scripts(scene_nwo)
        if self.game in {'halo3', 'halo3odst', 'halo4'} and scene_nwo.cinematic_disable_letterbox:
            letterbox = script_from_text(self.corinth, 'cinematic_show_letterbox_immediate 0')
            header = scripts['header']
            scripts['header'] = f'{letterbox}\n{header}' if header else letterbox
        if self.game == 'reach':
            self._write_reach_root_metadata(root, scene_nwo, channel_type_value, scripts)
        else:
            for field, text in scripts.items():
                self._set_script(root, field, text)

        # Add scenes to cinematic
        scene_paths = [cs.name for cs in cinematic_scenes]
        if scene_paths:
            scenes = self.block(root, 'scenes')
            if not preserve_unexported_scenes:
                scenes.clear()
            existing = {Path(reference.RelativePathWithExtension): index
                        for index, row in enumerate(scenes)
                        if (reference := self.reference(row, 'scene')) is not None}
            for sp in scene_paths:
                scene_path = Path(Path(self.tag_path.RelativePath).parent, sp)
                index = existing.get(scene_path.with_suffix('.cinematic_scene'))
                element = scenes[scenes.add() if index is None else index]
                self.set_reference(element, 'scene', scene_path.with_suffix(".cinematic_scene"))
                if self.corinth:
                    self.set_reference(element, 'data', scene_path.with_suffix(".cinematic_scene_data"))
        
        needs_cinematic_scenario_update = True
        if scenario_path is None:
            tag_path = self.reference(settings, 'scenario')
            if tag_path is not None:
                path = Path(tag_path.Filename)
                if path.exists():
                    scenario_path = path
                    needs_cinematic_scenario_update = False
        
        if scenario_path is not None:
            with CinematicScenarioDocument(scenario_path, tags_root=self.tags_dir,
                                           game=self.game, must_exist=True) as scenario:
                # Set link to scenario in cinematic tag
                if needs_cinematic_scenario_update:
                    self.set_reference(settings, 'scenario', scenario.path)
                    zone_set_index = scenario.link_cinematic(self.tag_path, zone_set)
                    if zone_set_index is not None:
                        self._set_value(settings, 'zone set', zone_set_index)

                scenario.update_anchors(cinematic_scenes, self.corinth)
                if not self.corinth:
                    scenario.update_cinematic_resource()
                    scenario.remove_generated_script()

                if scenario.scenario_type() == 1:
                    utils.print_warning(f"{scenario.path} is set to Multiplayer. Cinematics will crash if you attempt to run them\nSwitch the scenario type to Solo before playing cinematic")


class NativeCinematicTag(CinematicTag):
    """Native cinematic scene discovery and import, without playback initialization."""
    tag_ext = 'cinematic'

    def __init__(self, path='', **kwargs):
        kwargs.setdefault('tag_must_exist', True)
        super().__init__(path, **kwargs)

    def scene_references(self):
        return [(self.reference(element, 'scene'),
                 self.reference(element, 'data') if self.corinth else None)
                for element in self.block(self.tag.root(), 'scenes')]

    def scenario_reference(self):
        settings = self.required_field(self.tag.root(), 'scenario and zone set').as_struct()
        return self.reference(settings, 'scenario'), self.value(settings, 'zone set')

    def resolve_environment(self, zone_set=''):
        reference, index = self.scenario_reference()
        with CinematicImportDocument(self.path, tags_root=self.tags_root,
                game=self.game, definitions=self.definitions, must_exist=True) as document:
            return document.resolve_environment(reference, index, zone_set=zone_set)

    def playback_bsp_zone_flags(self):
        playback = self.required_field(self.tag.root(), 'cinematic playback').as_struct()
        if playback is None:
            raise ValueError(f'{self.path}: cinematic playback is not a structure')
        field = playback.field('bsp zone flags')
        return field.value if field is not None else None

    def to_blender(self, film_aperture, import_scenario=False, specific_scene='', *, zone_set=''):
        root = self.tag.root()
        settings = self.scene_nwo
        if self.game in {'reach', 'halo2a'}:
            transition = self.reference(root, 'transition settings')
            selection = transition.RelativePathWithExtension if transition is not None else ''
            settings.cinematic_transition_settings = selection
            settings[self.TRANSITION_BASELINE] = selection
        channel = self.required_field(root, 'channel type')
        value = channel.value
        settings.cinematic_channel_type = str(channel.options().names.index(value) if isinstance(value, str) else value)
        for direction in ('in', 'out'):
            setattr(settings, f'cinematic_easing_{direction}_time', self.value(root, f'easing {direction} time'))
            color = root.field(f'fade {direction} color')
            if color is not None:
                value = color.value
                setattr(settings, f'cinematic_fade_{direction}_color', (value.red, value.green, value.blue))
                setattr(settings, f'cinematic_fade_{direction}_time', self.value(root, f'fade {direction} time') / 30)
        if self.game == 'reach':
            settings[self.EASING_BASELINES] = {'imported': {
                direction: getattr(settings, f'cinematic_easing_{direction}_time')
                for direction in ('in', 'out')
            }}
        for field, prop in self.ROOT_SCRIPTS.items():
            script = self.required_field(root, field).as_struct()
            setattr(settings, prop, bytes(self.value(script, 'script')).rstrip(b'\x00').decode('utf-8-sig'))
            setattr(settings, prop + '_use_text', False)
        bink = self.reference(root, 'bink movie') if root.field('bink movie') is not None else None
        settings.cinematic_bink_movie = bink.RelativePathWithExtension if bink is not None else ''
        if self.game in {'reach', 'halo2a'}:
            settings[self.BINK_REFERENCE_BASELINES] = {'imported': settings.cinematic_bink_movie}
        flags = root.field('flags')
        if self.game == 'halo2a':
            playback = {prop: flags.get_flag(name) for name, prop in self.PLAYBACK_FLAGS.items()}
            playback[self.PLAYBACK_FILENAME] = self.value(root, 'bink movie on disc')
            for prop, value in playback.items():
                setattr(settings, prop, value)
            settings[self.PLAYBACK_BASELINE] = playback
        else:
            settings.cinematic_outro = bool(flags is not None and flags.get_flag('Outro'))
        if self.game == 'reach':
            settings[self.ROOT_METADATA_BASELINES] = {'imported': {
                'channel type': min(4, int(settings.cinematic_channel_type)),
                'Outro': settings.cinematic_outro,
                **self._root_scripts(settings),
            }}
        self.scenario_bsp_mask = None
        # Scenario metadata supplies placement even when scenery is not imported.
        reference, _ = self.scenario_reference()
        environment = self.resolve_environment(zone_set)
        scenario_path, zone_set = environment.scenario, environment.zone_set
        self.scenario_bsp_mask = environment.bsp_mask
        if environment.warning:
            utils.print_warning(environment.warning)
        if scenario_path and not self.path_exists(reference):
            utils.print_step(f'Resolved cinematic scenario: {scenario_path}')
        scenes = []
        for scene, data in self.scene_references():
            if not self.path_exists(scene) or (self.corinth and not self.path_exists(data)):
                continue
            if specific_scene and scene.RelativePathWithExtension != specific_scene:
                continue
            result = SceneData(film_aperture, self.tag_path.ShortName)
            if self.corinth:
                result.from_scene_corinth(scene, data)
            else:
                result.from_scene(scene)
            scenes.append(result)
        return scenes, scenario_path, zone_set


class SceneData:
    def __init__(self, film_aperture, cinematic_name):
        self.name = ""
        self.blender_scene = None
        self.camera_objects = []
        self.extra_camera_objects = []
        self.object_animations = []
        self.anchor_name = ""
        self.actions = []
        self.shot_frames = []
        self.lighting_infos = []
        
        self.film_aperture = film_aperture
        self.cinematic_name = cinematic_name
        
    def from_scene(self, scene_tagpath):
        with NativeCinematicSceneTag(path=scene_tagpath) as scene:
            self.name, self.blender_scene, self.camera_objects, self.object_animations, self.anchor_name, self.actions, self.shot_frames, self.lighting_infos = scene.to_blender(self.film_aperture, self.cinematic_name, scene)
            self._split_extra_cameras()
    
    def from_scene_corinth(self, scene_tagpath, scene_data_tagpath):
        with NativeCinematicSceneTag(path=scene_tagpath) as scene:
            with CinematicSceneDataTag(path=scene_data_tagpath) as data:
                self.name, self.blender_scene, self.camera_objects, self.object_animations, self.anchor_name, self.actions, self.shot_frames, self.lighting_infos = scene.to_blender(self.film_aperture, self.cinematic_name, data)
                self._split_extra_cameras()

    def _split_extra_cameras(self):
        # Shot-indexed actor/lighting consumers must only see the main cameras.
        extras = {item.camera for item in self.blender_scene.nwo.cinematic_extra_cameras}
        self.extra_camera_objects = [camera for camera in self.camera_objects if camera in extras]
        self.camera_objects = [camera for camera in self.camera_objects if camera not in extras]
