"""Lightmapper region settings without the ManagedBlam field interface."""
import math
from pathlib import Path
import shutil
from .backend import TagDocument
from dataclasses import dataclass
from .backend import TagReference


@dataclass(frozen=True)
class CinematicDynamicLight:
    reference: TagReference
    follow_object: bool
    use_marker: bool
    direction: float
    front_back: float
    distance: float
    source_index: int = 0


class CinematicLightingDocument(TagDocument):
    tag_ext = 'new_cinematic_lighting'

    def lighting_source(self):
        from .cinematic_lighting_source import CinematicLightingSource, snapshot
        return CinematicLightingSource(self.game, self.path, snapshot(self.tag.root()))

    def seed_from_template(self, template):
        """Initialize a missing lighting tag and local light copies, never overwrite edits."""
        if not self.tag_is_new or not template:
            return
        if self.read_only:
            raise RuntimeError('Cannot create lighting templates during a read-only operation')
        with TagDocument(template, tags_root=self.tags_root, game=self.game,
                         extension=self.tag_ext, must_exist=True) as source:
            self._tag = self.api.TagFile.read(source.system_path)
        references = []
        block = self.tag.root().field('dynamic lights')
        for element in block.as_block() if block is not None else ():
            reference = self.reference(element, 'light')
            if reference is not None:
                references.append((element, reference))
        # Resolve every source before creating any dependencies, so a missing
        # template never silently produces a partially populated lighting tag.
        copies = {}
        for _, reference in references:
            if reference.RelativePathWithExtension in copies:
                continue
            name = f'{self.system_path.stem}_light{len(copies) + 1}.light'
            destination = self.system_path.with_name(name)
            source = Path(reference.Filename)
            if not destination.is_file() and not source.is_file():
                raise FileNotFoundError(f'Missing cinematic template light: {source}')
            copies[reference.RelativePathWithExtension] = (source, destination)
        for source, destination in copies.values():
            if destination.is_file():
                continue
            destination.parent.mkdir(parents=True, exist_ok=True)
            try:
                with source.open('rb') as original, destination.open('xb') as output:
                    shutil.copyfileobj(original, output)
            except FileExistsError:
                pass
        for element, reference in references:
            self.set_reference(element, 'light', copies[reference.RelativePathWithExtension][1])
        self.tag_has_changes = True

    def write_authored_profile(self, profile, source_data=''):
        from .cinematic_lighting_profile import native_parameters, update_native_parameters
        from .cinematic_lighting_source import CinematicLightingSource

        def write_fields(struct, values):
            for name, value in values.items():
                field = self.required_field(struct, name)
                if (block := field.as_block()) is not None:
                    block.clear()
                    for row in value:
                        write_fields(block[block.add()], row)
                elif (array := field.as_array()) is not None:
                    for row, entry in zip(array, value, strict=True):
                        write_fields(row, entry)
                elif (nested := field.as_struct()) is not None:
                    write_fields(nested, value)
                elif field.type_name == 'real rgb color':
                    field.set(type(field.value)(*value))
                elif field.type_name == 'tag reference':
                    field.set(tuple(value) if value is not None else None)
                elif field.type_name.endswith(' flags'):
                    for _, flag, enabled in field.options().flags:
                        if enabled != (flag in value):
                            field.set_flag(flag, flag in value)
                else:
                    field.set(value)

        root = self.tag.root()
        if source_data:
            source = CinematicLightingSource.from_json(source_data)
            if source.game != self.game:
                raise ValueError(f'Lighting settings are for {source.game}, expected {self.game}')
            write_fields(root, update_native_parameters(source, profile))
            self.tag_has_changes = True
            return
        write_fields(root, native_parameters(self.game, profile))
        dynamic = self.block(root, 'dynamic lights')
        dynamic.clear()
        tag = profile['dynamic_tag']
        if tag:
            row = dynamic[dynamic.add()]
            self.set_reference(row, 'light', tag)
            flags = self.required_field(row, 'Flags')
            flags.set_flag('follow object', profile['dynamic_follow'])
            flags.set_flag('position at marker', profile['dynamic_at_marker'])
            write_fields(row, {'Direction': profile['dynamic_yaw'], 'Front-Back': profile['dynamic_angle'],
                               'Distance': profile['dynamic_distance']})
        self.tag_has_changes = True

    def dynamic_lights(self):
        result = []
        field = self.tag.root().field('dynamic lights')
        for source_index, element in enumerate(field.as_block() if field is not None else ()):
            reference = self.reference(element, 'light')
            if not self.path_exists(reference):
                continue
            flags = self.required_field(element, 'Flags')
            result.append(CinematicDynamicLight(reference, flags.get_flag('follow object'),
                          flags.get_flag('position at marker'), self.value(element, 'Direction'),
                          self.value(element, 'Front-Back'), self.value(element, 'Distance'), source_index))
        return result


class LightmapperGlobalsDocument(TagDocument):
    tag_ext = 'lightmapper_globals'

    def quality_names(self):
        return [self.value(element, 'name') for element in self.block(self.tag.root(), 'quality settings')]

    def settings(self, name):
        field = self.required_field(self.tag.root(), name)
        result = field.as_struct()
        if result is None:
            raise TypeError(f'{self.path}: {name!r} is not a settings struct')
        return result

    def restrict_to_region(self, minimum, maximum):
        minimum, maximum = tuple(minimum), tuple(maximum)
        if len(minimum) != 3 or len(maximum) != 3:
            raise ValueError('A lightmap region needs three minimum and maximum coordinates')
        if any(not math.isfinite(v) for v in minimum + maximum) or any(a > b for a, b in zip(minimum, maximum)):
            raise ValueError('Invalid lightmap region bounds')
        global_settings = self.settings('Global lightmapper settings')
        local_settings = self.settings('Local lightmapper settings')
        for name, value in (('Indirect Restrict AABB Min', minimum), ('Indirect Restrict AABB Max', maximum)):
            field = self.required_field(global_settings, name)
            field.set(type(field.value)(*value))
        self.required_field(global_settings, 'Global flags').set_flag('Restrict lightmap samples to Maya regions', True)
        self.required_field(local_settings, 'Local flags').set_flag('Enable AO', True)
        mode = self.required_field(global_settings, 'Mode')
        if mode.value == 'Direct only' or (isinstance(mode.value, int) and mode.value < 1):
            mode.set(1)
        self.tag_has_changes = True

    def clear_region_restriction(self):
        settings = self.settings('Global lightmapper settings')
        self.required_field(settings, 'Global flags').set_flag('Restrict lightmap samples to Maya regions', False)
        self.tag_has_changes = True
