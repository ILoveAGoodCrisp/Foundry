"""Build-time feature switches, intentionally absent from user preferences."""

from pathlib import Path

# The release packager reads this file via runpy.run_path. Source installs
# can also find the native builder, which is absent from installed ZIPs.
_blender_source = Path(__file__).resolve().parent.parent.parent
LIVE_VIEW = (
    __name__ != '<run_path>'
    and (_blender_source / 'build_game_view_capture.py').is_file()
)

# Keep TagTest for gameplay and enable Sapien authoring for Reach in dev builds.
TAGTEST_LIVE_VIEW_EDITING = False
REACH_SAPIEN_LIVE_VIEW = LIVE_VIEW

# Controls the standalone Mantini bundle and its Blender launcher.
MANTINI_STANDALONE = False
