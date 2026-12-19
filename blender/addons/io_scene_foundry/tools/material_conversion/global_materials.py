"""Match shader physics materials against the destination game's globals."""
from pathlib import Path
import re

from ...tags.backend import TagDocument, read_only_tags
from ...tags.shader_materials import (
    SHADER_MATERIAL_PROPERTIES, global_material_names, halo1_material_names, resolved_shader_materials,
    shader_material_names,
)
from .model import Diagnostic


# Halo 2 globals' "old materials" table maps CE's fixed enum into the new
# hierarchy. Its original woody plant entry was replaced by tough_organic_wood.
_CE_MATERIALS = {
    'dirt': 'tough_terrain_dirt',
    'sand': 'tough_terrain_sand',
    'stone': 'hard_terrain_stone',
    'snow': 'soft_terrain_snow',
    'wood': 'tough_organic_wood',
    'metal_hollow': 'hard_metal_thick',
    'metal_thin': 'hard_metal_thin',
    'metal_thick': 'hard_metal_solid',
    'rubber': 'tough_inorganic_rubber',
    'glass': 'brittle_glass',
    'force_field': 'energy_shield_thin',
    'grunt': 'soft_organic_flesh_grunt',
    'hunter_armor': 'hard_metal_thick_cov_hunter',
    'hunter_skin': 'soft_organic_flesh_hunter',
    'elite': 'soft_organic_flesh_elite',
    'jackal': 'soft_organic_flesh_jackal',
    'jackal_energy_shield': 'energy_shield_thick_cov',
    'engineer_skin': 'soft_organic_flesh_prophet',
    'engineer_force_field': 'energy_shield_thin_cov',
    'flood_combat_form': 'tough_floodflesh_combatform',
    'flood_carrier_form': 'tough_floodflesh_carrierform',
    'cyborg_armor': 'hard_metal_thin_hum_masterchief',
    'cyborg_energy_shield': 'energy_shield_thin_hum_masterchief',
    'human_armor': 'tough_inorganic_armor_hum',
    'human_skin': 'soft_organic_flesh_human',
    'sentinel': 'brittle_elec_for_sentinel',
    'monitor': 'brittle_elec_for',
    'plastic': 'tough_inorganic_plastic',
    'water': 'liquid_thin_water',
    'leaves': 'soft_organic_plant_leafy',
    'elite_energy_shield': 'energy_shield_thin_cov_elite',
    'ice': 'hard_terrain_ice',
    'hunter_shield': 'hard_metal_solid_cov_hunter',
}
_TO_CE = {value: key for key, value in _CE_MATERIALS.items()}
_TO_CE.update({
    'hard_terrain': 'stone', 'tough_terrain': 'dirt', 'soft_terrain': 'dirt',
    'hard_terrain_glass': 'glass', 'tough_terrain_woodfloor': 'wood',
    'soft_organic_plant': 'leaves', 'soft_inorganic_vinyl': 'plastic',
    'soft_organic_flesh_engineer': 'engineer_skin', 'tough_inorganic_armor': 'human_armor',
    'hard_metal_thin_for_sentinel': 'sentinel', 'hard_metal_thin_for_monitor': 'monitor',
    'hard_metal_thick_for_sentinel': 'sentinel', 'energy': 'force_field', 'liquid': 'water',
})

_RENAMED = {
    'hard_metal_thin_hum_masterchief': 'hard_metal_thin_hum_spartan',
    'energy_shield_thin_hum_masterchief': 'energy_shield_thin_hum_spartan',
    'energy_holo': 'energy_hologram',
    'energy_shield_invincible': 'energy_shield_invulnerable',
    'hard_metal_thick_cov_ghost': 'hard_metal_thin_cov_ghost',
}
_RENAMED.update({value: key for key, value in _RENAMED.items()})

# More specific than the top-level "soft", "tough" and "hard" groups.
_FALLBACKS = {
    'soft_floodflesh': 'soft_organic_flesh',
    'tough_floodflesh': 'tough_organic_flesh',
    'hard_floodflesh': 'tough_organic_flesh',
    'submerged_default_material': 'default_material',
}


def _key(name):
    return re.sub(r'[\s_()-]+', '_', name.casefold()).strip('_')


def _match(name, targets):
    key = _key(name)
    if key in targets:
        return targets[key]
    # Try renamed entries before dropping specialisations such as vehicle
    # or character names. Always return the spelling in the destination tag.
    parent = _CE_MATERIALS.get(key, key)
    while parent:
        renamed = _RENAMED.get(parent)
        for candidate in (parent, renamed, _TO_CE.get(parent), _TO_CE.get(renamed), _FALLBACKS.get(parent)):
            if candidate in targets:
                return targets[candidate]
        parent = parent.rpartition('_')[0]
    # A short custom name (e.g. "concrete") can have one clear qualified match.
    matches = [value for target, value in targets.items() if target.endswith('_' + key)]
    return matches[0] if len(matches) == 1 else None


def _source_names(material, result):
    """Older blends may have only a source tag, or just its first material."""
    names = shader_material_names(material)
    origin = material.get('template_origins', {}).get('template_material')
    if (not origin or 'shader_material_defaults' in material.nwo or origin.get('game') != result.source_game
            or not origin.get('path') or Path(origin['path']) != Path(material.nwo.shader_path)):
        return names
    from ...tags.imported_templates import source_root
    try:
        with read_only_tags(), TagDocument(origin['path'], tags_root=source_root(origin), game=result.source_game,
                                          must_exist=True, allow_linked_read=True) as tag:
            original = resolved_shader_materials(tag)
    except Exception as error:
        result.diagnostics.append(Diagnostic('global_material', f'Could not recover original material names: {error}'))
        return names
    return tuple(name if name or material.nwo.is_property_set(prop) else original.get(prop, '')
                 for prop, name in zip(SHADER_MATERIAL_PROPERTIES, names))


def convert_global_materials(material, result, project):
    names = _source_names(material, result)
    if not any(names):
        return
    if result.target_game == 'halo1':
        available = halo1_material_names()
    elif getattr(project, 'game', None) == result.target_game:
        available = global_material_names(project)
    else:
        available = ()
    if not available:
        result.diagnostics.append(Diagnostic('global_material',
            'Kept the original material names because the destination material list was unavailable', 'info'))
    targets = {_key(name): name for name in available}
    for prop, name in zip(SHADER_MATERIAL_PROPERTIES, names):
        if not name:
            continue
        match = name if not available or name in available else _match(name, targets)
        # Materialise inherited and legacy values, even for an exact match.
        setattr(material.nwo, prop, match or name)
        if match is None:
            result.diagnostics.append(Diagnostic('global_material',
                f'Kept "{name}" because no matching global material was found in the destination game'))
        elif match != name:
            result.diagnostics.append(Diagnostic('global_material', f'Global material "{name}" mapped to "{match}"', 'info'))
