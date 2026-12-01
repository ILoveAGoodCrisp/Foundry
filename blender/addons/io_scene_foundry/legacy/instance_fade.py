"""Halo 3/ODST instance pixel-fade naming conventions."""
import re


# Values are integers in the BSP tag. Leave trailing authoring/duplicate text
# (e.g. _01 or Blender's .001) intact when removing the convention.
PIXEL_FADE = re.compile(r'@([0-9]+)-([0-9]+)')


def instance_pixel_fade(name):
    match = PIXEL_FADE.search(name)
    return (int(match[1]), int(match[2])) if match else (0, 0)


def strip_instance_pixel_fade(name):
    return PIXEL_FADE.sub('', name)


def instance_pixel_fade_name(name, start, end):
    """Rebuild the suffix from editable properties, including clearing it."""
    name = strip_instance_pixel_fade(name)
    return f'{name}@{start}-{end}' if start or end else name
