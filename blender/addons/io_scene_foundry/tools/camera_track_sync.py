

from pathlib import Path
import bpy
from .. import utils
from ..exceptions import ExportCancelled
from ..tags.camera_track import CameraTrackTag


def camera_action_track(animation, preferred_camera=None, *, object_scope=None, for_graph=False):
    """Resolve each animation's camera, including older multi-camera imports."""
    tracks = [track for track in animation.action_tracks
              if track.object is not None and track.object.type == 'CAMERA' and track.action
              and (object_scope is None or track.object in object_scope)]
    if for_graph:
        tracks = [track for track in tracks if not track.is_shape_key_action
                  and (not track.action.slots
                       or any(slot.target_id_type in {'OBJECT', 'UNSPECIFIED'} for slot in track.action.slots))]
    preferred = [track for track in tracks if track.object == preferred_camera]
    if preferred:
        tracks = preferred
    if len(tracks) > 1:
        if for_graph:
            raise ExportCancelled(f'{animation.name} has multiple camera action tracks. Keep one camera per animation')
        raise ExportCancelled(
            f'Animation {animation.name} has multiple camera actions. Select its camera '
            'in the Camera Track Set settings or remove the duplicate action tracks')
    if not tracks:
        reason = 'no assigned camera action' if object_scope is None else 'no camera action in the export scope'
        utils.print_warning(f'Animation {animation.name} has {reason}. Skipping')
        return None
    return tracks[0]


def export_current_action_as_camera_track(context, asset_path, scope='ACTIVE'):
    scene_nwo = utils.get_scene_props()
    animations = scene_nwo.animations
    if len(animations) < 1:
         return print("\nNo animations in scene. Please ensure atleast one camera animation is set up in the Foundry animation panel")
     
    if scope == 'ACTIVE':
        if not 0 <= scene_nwo.active_animation_index < len(animations):
            return print("\nNo active camera animation. Export Cancelled")
        animations = [animations[scene_nwo.active_animation_index]]

    # Resolve the complete request before writing, so an ambiguous assignment
    # cannot leave a partially exported set. Explicit camera selection takes
    # precedence when that camera has a track in the animation.
    object_scope = utils.export_object_scope(context, scene_nwo)
    plans = []
    for animation in animations:
        track = camera_action_track(animation, scene_nwo.camera_track_camera, object_scope=object_scope)
        if track is not None:
            plans.append((animation, track))
    original_states = {}
    original_frame = context.scene.frame_current
    try:
        for animation, track in plans:
            camera = track.object
            if camera not in original_states:
                data = camera.animation_data
                original_states[camera] = ((data.action, data.action_slot, data.last_slot_identifier)
                                           if data is not None else None)
            animation_data = camera.animation_data_create()

            slot_id = ""
            if track.action.slots:
                slot = track.action.slots.active or track.action.slots[0]
                slot_id = slot.identifier
            animation_data.last_slot_identifier = slot_id
            animation_data.action = track.action

            tag_path = Path(utils.relative_path(asset_path), animation.name + '.camera_track')
            with CameraTrackTag(path=tag_path) as camera_track:
                from ..tags.imported_templates import initialize_document
                initialize_document(track.action, camera_track, "camera_track")
                camera_track.to_tag(context, animation, camera)
            print(f"\nCamera Track [{animation.name}] exported to {camera_track.path}")
    finally:
        for camera, state in original_states.items():
            if state is None:
                camera.animation_data_clear()
            else:
                original_action, original_slot, original_identifier = state
                camera.animation_data.action = original_action
                if original_action is not None:
                    camera.animation_data.action_slot = original_slot
                camera.animation_data.last_slot_identifier = original_identifier
        context.scene.frame_set(original_frame)
