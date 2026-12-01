"""Retire an unused automatic scene entry when importing a cinematic asset."""

DEFAULT_SCENE_PLACEHOLDER = 'foundry_default_cinematic_scene'


def remove_unused_cinematic_placeholder(settings, imported_scenes):
    """Remove only a known unused placeholder, never a Blender scene itself.

    Older unmarked entries are ambiguous and remain authored data. Call only
    after a successful import: missing scenes and failed imports must not
    consume the default entry.
    """
    if not imported_scenes:
        return
    entries = settings.cinematic_scenes
    for index in range(len(entries) - 1, -1, -1):
        item = entries[index]
        if not item.get(DEFAULT_SCENE_PLACEHOLDER, False):
            continue
        scene = item.scene
        unused = (
            item.name == '010' and scene == settings.id_data
            and scene not in imported_scenes
            and not scene.objects and scene.camera is None
            and scene.animation_data is None and not scene.timeline_markers
            and (scene.frame_start, scene.frame_end) == (1, 250)
            and not scene.nwo.cinematic_events
            and not scene.nwo.cinematic_extra_cameras
            and scene.nwo.cinematic_anchor is None
            and not scene.nwo.texture_camera_override_settings
            and item.reset_object_lighting == '0'
            and not item.header and not item.footer
            and not item.header_use_text and not item.footer_use_text
            and item.header_text is None and item.footer_text is None
            and not (set(item.keys()) - {
                DEFAULT_SCENE_PLACEHOLDER, 'name', 'scene', 'reset_object_lighting',
                'header', 'footer', 'header_use_text', 'footer_use_text',
                'header_text', 'footer_text'})
        )
        # Once imported or authored, this entry must never become an automatic
        # placeholder again, even if the user later clears its scene contents.
        del item[DEFAULT_SCENE_PLACEHOLDER]
        if unused:
            entries.remove(index)
