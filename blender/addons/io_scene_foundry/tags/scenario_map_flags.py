"""Authored Reach map flags, excluding the separate player override and cinematic controls."""
from dataclasses import dataclass


@dataclass(frozen=True)
class Flag:
    bit: int
    native: str
    property: str
    label: str
    timing: str
    description: str

    @property
    def mask(self):
        return 1 << self.bit


FLAGS = (
    Flag(0, 'always draw sky', 'always_draw_sky', 'Always Draw Sky 0', 'LIVE',
         'Draw sky slot 0 even when no sky polygons are visible'),
    Flag(12, 'in space', 'in_space', 'In Space', 'LIVE', 'Use the space HUD rules, including hiding the compass'),
    Flag(2, 'symmetric multiplayer map', 'symmetric_map', 'Symmetric Multiplayer Map', 'STARTUP',
         'Mark the map as symmetric for multiplayer'),
    Flag(4, 'characters use previous mission weapons', 'carry_weapons', 'Use Previous Mission Weapons', 'STARTUP',
         'Allow characters to carry their previous mission weapons into this map'),
    Flag(6, 'snap to white at start', 'start_white', 'Start With a White Screen', 'STARTUP',
         'Start the map with a white screen'),
    Flag(8, 'big vehicle use center point for light sampling', 'vehicle_center_light', 'Sample Large Vehicles at Center', 'STARTUP',
         'Sample lighting at the center of large vehicles'),
    Flag(13, 'survival', 'survival_map', 'Survival Map', 'STARTUP',
         'Mark this scenario as a Firefight map'),
    Flag(1, "don't strip pathfinding", 'keep_pathfinding', 'Keep Pathfinding', 'BUILD',
         'Keep pathfinding data in multiplayer cache builds'),
    Flag(5, 'lightmaps smooth palettes with neighbors', 'smooth_lightmap_palettes', 'Smooth Neighboring Lightmap Palettes', 'BUILD',
         'Smooth lightmap palettes with their neighbors during a lighting build'),
    Flag(9, "don't use campaign sharing", 'disable_campaign_sharing', 'Disable Campaign Sharing', 'BUILD',
         'Exclude this scenario from campaign cache sharing'),
    Flag(10, "ignore size and can't ship", 'ignore_cache_size', 'Ignore Cache Size Limit', 'BUILD',
         'Allow an oversized development cache and mark it as unsuitable for shipping'),
    Flag(11, 'always run lightmaps per-bsp', 'lightmap_per_bsp', 'Always Lightmap Per BSP', 'BUILD',
         'Run the lighting pass separately for each BSP'),
    Flag(14, 'do not strip variants', 'keep_variants', 'Keep Variants', 'BUILD',
         'Keep variant data in cache builds'),
)
MASK = sum(item.mask for item in FLAGS)
LIVE_MASK = sum(item.mask for item in FLAGS if item.timing == 'LIVE')
STARTUP_MASK = sum(item.mask for item in FLAGS if item.timing == 'STARTUP')
BUILD_MASK = sum(item.mask for item in FLAGS if item.timing == 'BUILD')


def names(options):
    return tuple(name.partition('#')[0].rstrip('!') for name in options)


def supported(options, mask=MASK):
    canonical = names(options)
    return all(flag.bit < len(canonical) and canonical[flag.bit] == flag.native
               for flag in FLAGS if flag.mask & mask)


def read(root):
    field = root.field('flags')
    if field is None or field.wire_width != 2:
        return None
    options = tuple(field.options().names)
    if not supported(options):
        return None
    return sum(flag.mask for flag in FLAGS if field.get_flag(options[flag.bit]))


def validate(before, after):
    if (before is None) != (after is None) or after is not None and (type(after) is not int or after & ~MASK):
        raise ValueError('Reload World Settings to edit the supported map flags.')
    return after


def stage(root, before, after):
    if after is None or before == after:
        return
    field = root.field('flags')
    options = tuple(field.options().names)
    for flag in FLAGS:
        if (before ^ after) & flag.mask:
            field.set_flag(options[flag.bit], bool(after & flag.mask))
