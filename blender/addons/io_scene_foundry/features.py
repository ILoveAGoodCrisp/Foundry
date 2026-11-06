"""Build-time feature switches, intentionally absent from user preferences."""

# Retain the experimental implementation while excluding its operators,
# viewport engine, handlers, shortcuts and UI from packaged builds.
LIVE_VIEW = False
