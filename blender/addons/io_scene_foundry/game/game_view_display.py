"""Shared display bounds for loading and live game frames."""


def content_rect(area, region):
    """Usable window pixels, excluding Blender's overlapping edge regions."""
    left, bottom = region.x, region.y
    right, top = left + region.width, bottom + region.height
    for other in area.regions:
        if other == region or other.width <= 1 or other.height <= 1:
            continue
        if (other.x >= right or other.x + other.width <= left
                or other.y >= top or other.y + other.height <= bottom):
            continue
        if other.alignment == 'TOP': top = min(top, other.y)
        elif other.alignment == 'BOTTOM': bottom = max(bottom, other.y + other.height)
        elif other.alignment == 'LEFT': left = max(left, other.x + other.width)
        elif other.alignment == 'RIGHT': right = min(right, other.x)
    return left - region.x, bottom - region.y, right - region.x, top - region.y


def display_rect(area, region, window_manager):
    if getattr(window_manager, 'nwo_game_view_fit_panels', True):
        return content_rect(area, region)
    return 0, 0, region.width, region.height


def display_size(area, region, window_manager):
    left, bottom, right, top = display_rect(area, region, window_manager)
    return max(1, right - left), max(1, top - bottom)


def contains(rect, position):
    left, bottom, right, top = rect
    x, y = position
    return left <= x < right and bottom <= y < top


def follow_scale(view_size, rect):
    """Fit around Blender's optical centre, preserving native overlay alignment.

    A sidebar need not have a matching toolbar on the other side. Keep the
    camera's projection centred and leave enough room at every visible edge.
    """
    width, height = view_size
    left, bottom, right, top = rect
    return (max(0, min(width - 2 * left, 2 * right - width)) / width,
            max(0, min(height - 2 * bottom, 2 * top - height)) / height)
