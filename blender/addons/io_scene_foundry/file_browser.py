"""File browser filters for Halo tag extensions."""


MAX_FILTER_LENGTH = 255


def tag_file_filter(*extensions):
    """Build a Blender-compatible glob from exact tag extensions.

    Blender ignores individual patterns of 16 characters or more and truncates
    the combined filter at 255 characters. Keep both ends of long extensions
    so their tag classes remain recognizable and distinct.
    """
    patterns = []
    for extension in extensions:
        name = extension.lstrip('.')
        pattern = '*.' + name
        if name == 'scenario_required_resource':
            # Other scenario resource classes share the same prefix and suffix.
            pattern = '*.s*required*ce'
        elif name == 'multiplayer_object_type_list':
            pattern = '*.mult*ype_list'
        elif len(pattern) > 15:
            pattern = pattern[:9] + '*' + pattern[-5:]
        patterns.append(pattern)
    glob = ';'.join(dict.fromkeys(patterns))
    # A truncated filter silently hides tags from the end of the list.
    return glob if len(glob) <= MAX_FILTER_LENGTH else '*'
