"""Color-space identities shared by bitmap import, baking and export."""

DATA = 'data'
LINEAR_REC709 = 'lin_rec709_scene'
SRGB = 'srgb_rec709_display'
SRGB_IDS = {SRGB, 'srgb_rec709_scene'}

_LEGACY_NAMES = {DATA: 'Non-Color', LINEAR_REC709: 'Linear Rec.709', SRGB: 'sRGB'}
_LEGACY_IDS = {name: space for space, name in _LEGACY_NAMES.items()}
_LEGACY_IDS.update({'Raw': DATA, 'Linear': LINEAR_REC709})


def bitmap_color_space_id(image):
    settings = image.colorspace_settings
    if settings.is_data:
        return DATA
    return getattr(settings, 'interop_id', '') or _LEGACY_IDS.get(settings.name, '')


def set_bitmap_color_space(image, space):
    settings = image.colorspace_settings
    if hasattr(settings, 'interop_id'):
        try:
            settings.interop_id = space
            return
        except TypeError:
            # Older OCIO configurations may omit interop IDs.
            pass
    if space == DATA:
        settings.is_data = True
    else:
        settings.name = _LEGACY_NAMES[space]
