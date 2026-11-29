"""Build-time feature switches, intentionally absent from user preferences."""

# Controls registration of the Live View engine, operators, shortcuts and UI.
# The TagTest capture loader was quarantined by Microsoft Defender.
LIVE_VIEW = False

# Controls the standalone Mantini bundle and its Blender launcher.
MANTINI_STANDALONE = False

# Ship TagTest Live View as a gameplay preview while live editing is in development.
TAGTEST_LIVE_VIEW_EDITING = False

# Keep the Reach editor host available in code while its Live View is paused.
REACH_SAPIEN_LIVE_VIEW = False
