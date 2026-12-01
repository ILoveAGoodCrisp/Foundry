"""Read-only cinematic environment resolution and actor animation matching."""
from dataclasses import dataclass
from pathlib import Path
import re

from .backend import TagDocument


def tag_path_key(path):
    return '/'.join(part for part in str(path).replace('\\', '/').split('/') if part).casefold()


def cinematic_animation_shots(animations, identifier, active_shots):
    """Match the actor identifier, not just the numeric suffix of a shared graph."""
    expected = {f'{identifier}_{shot + 1}'.casefold(): shot + 1 for shot in active_shots}
    matches = {}
    for index, name in animations:
        name = re.sub(r'\.\d{3,}$', '', name).casefold()
        shot = expected.get(name)
        if shot is not None:
            matches[shot] = index
    return matches


def apply_cinematic_actor_settings(camera, actors, all_actors, shadow_choices=None, high_res_choices=None):
    """Import visibility and known actor choices into editable camera controls."""
    actors = set(actors)
    choices = {actor: enabled for actor, enabled in (shadow_choices or {}).items()
               if actor in actors and enabled is not None}
    uniform = bool(actors) and len(choices) == len(actors) and len(set(choices.values())) == 1
    settings = camera.nwo
    settings.actors.clear()
    if actors == set(all_actors) and (not choices or uniform) and not high_res_choices:
        settings.actors_type = 'exclude'
        if uniform:
            settings.use_lightmap = next(iter(choices.values()))
    else:
        # Exclusion entries cannot override visible actors individually.
        settings.actors_type = 'include'
        for actor in sorted(actors, key=lambda item: item.name):
            entry = settings.actors.add()
            entry.actor = actor
            if actor in choices:
                entry.lightmap_shadow = 'ON' if choices[actor] else 'OFF'
            if high_res_choices and actor in high_res_choices:
                entry.high_res = 'ON' if high_res_choices[actor] else 'OFF'


@dataclass(frozen=True)
class CinematicEnvironment:
    scenario: str | None
    zone_set: str = ''
    bsp_mask: int | None = None
    warning: str = ''


class CinematicImportDocument(TagDocument):
    def cinematic_indices(self, cinematic):
        root = self.tag.root()
        field = root.field('cinematics')
        target = tag_path_key(cinematic)
        return [i for i, entry in enumerate(field.as_block() if field is not None else ())
                if (ref := self.reference(entry, 'name')) is not None
                and tag_path_key(ref.RelativePathWithExtension) == target]

    def cinematic_environment(self, cinematic, requested_index=-1, recovered=False, *, zone_set=''):
        root = self.tag.root()
        field = root.field('zone sets')
        zones = field.as_block() if field is not None else ()
        indices = self.cinematic_indices(cinematic)
        cinematic_mask = sum(1 << i for i in indices)
        matching = [i for i, zone in enumerate(zones)
                    if zone.field('cinematic zones') is not None
                    and int(self.value(zone, 'cinematic zones')) & cinematic_mask]
        if zone_set:
            selected = [i for i, zone in enumerate(zones) if self.value(zone, 'name') == zone_set][:1]
            if not selected:
                return CinematicEnvironment(str(self.system_path), bsp_mask=0,
                    warning=f'{self.path}: zone set {zone_set!r} does not exist; skipping BSP import')
        # An index in a missing scenario cannot be assumed to index its replacement.
        elif not recovered and 0 <= requested_index < len(zones):
            selected = [requested_index]
        else:
            # Prefer the matching zone set with the most active BSPs. max keeps
            # the first match when counts tie, including zero-BSP zone sets.
            selected = [max(matching, key=lambda i:
                (int(self.value(zones[i], 'bsp zone flags')) & 0xffffffff).bit_count())] if matching else []
        if not selected:
            return CinematicEnvironment(str(self.system_path), bsp_mask=0,
                warning=f'{self.path}: no zone set could be resolved for {cinematic}; skipping BSP import')
        mask = 0
        for index in selected:
            mask |= int(self.value(zones[index], 'bsp zone flags')) & 0xffffffff
        name = self.value(zones[selected[0]], 'name') if len(selected) == 1 else ''
        return CinematicEnvironment(str(self.system_path), name, mask)

    def resolve_environment(self, scenario_reference, zone_index, *, zone_set=''):
        if self.path_exists(scenario_reference):
            with CinematicImportDocument(scenario_reference, tags_root=self.tags_root,
                    game=self.game, definitions=self.definitions, must_exist=True) as scenario:
                return scenario.cinematic_environment(self.path, zone_index, zone_set=zone_set)
        if scenario_reference is None:
            return CinematicEnvironment(None, warning=f'{self.path}: no scenario reference to resolve')
        directory = Path(scenario_reference.Filename).parent
        candidates = sorted(directory.glob('*.scenario'),
            key=lambda p: (p.stem.casefold() != directory.name.casefold(), p.name.casefold()))
        failures = []
        for candidate in candidates:
            try:
                with CinematicImportDocument(candidate, tags_root=self.tags_root,
                        game=self.game, definitions=self.definitions, must_exist=True) as scenario:
                    if scenario.cinematic_indices(self.path):
                        return scenario.cinematic_environment(self.path, zone_index, recovered=True, zone_set=zone_set)
            except (OSError, ValueError, RuntimeError) as error:
                failures.append(f'{candidate.name}: {error}')
        detail = '; '.join(failures)
        return CinematicEnvironment(None, warning=(
            f'{self.path}: no scenario in {directory} references this cinematic'
            + (f' ({detail})' if detail else '')))
