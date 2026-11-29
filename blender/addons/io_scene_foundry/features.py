"""Build-time feature switches, intentionally absent from user preferences."""

from pathlib import Path

# Dev installs load the add-on from the source tree. Release packaging reads
# this file with runpy.run_path, and installed ZIPs lack the checkout's builder.
_blender_source = Path(__file__).resolve().parent.parent.parent
_DEVELOPMENT_BUILD = (
    __name__ != '<run_path>'
    and (_blender_source / 'build_game_view_capture.py').is_file()
)

# Keep the capture loader out of release ZIPs after the Defender detection.
LIVE_VIEW = _DEVELOPMENT_BUILD
TAGTEST_LIVE_VIEW_EDITING = LIVE_VIEW
REACH_SAPIEN_LIVE_VIEW = LIVE_VIEW

# Controls the standalone Mantini bundle and its Blender launcher.
MANTINI_STANDALONE = False
