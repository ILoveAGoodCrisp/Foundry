"""Editable endpoint objects for legacy physics joints."""


def configure_child_frame(marker, frame):
    frame.empty_display_type = 'ARROWS'
    frame.empty_display_size = marker.empty_display_size * .75
    # An authoring frame is referenced by its constraint, never emitted as a
    # skeleton node or an ordinary game marker.
    frame.nwo.is_frame = True
    frame.nwo.export_this = False
    marker.nwo.physics_constraint_child_frame = frame
    return frame
