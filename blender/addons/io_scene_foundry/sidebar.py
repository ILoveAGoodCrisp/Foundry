"""Shared sizing for Foundry, HaloScript and Mantini sidebar navigation."""
import blf
import bpy


def name_split_factor(context, names):
    scale = context.preferences.system.ui_scale or 1.0
    blf.size(0, context.preferences.ui_styles[0].widget.points * scale)
    labels = (bpy.app.translations.pgettext_iface(name) for name in names)
    # Include the icon, button padding and the rail's box padding.
    rail_width = max(blf.dimensions(0, name)[0] for name in labels) + 48 * scale
    region = context.region
    if region is None:
        view_width = 360
    else:
        view_width = abs(region.view2d.region_to_view(region.width, 0)[0] - region.view2d.region_to_view(0, 0)[0])
    # The sidebar's category tabs and panel margins are outside this layout.
    margin = 60 if getattr(context.preferences.system, 'show_panel_tabs_compact', False) else 52
    panel_width = max(view_width - margin * scale, 1.0)
    return min(0.9, rail_width / panel_width)
