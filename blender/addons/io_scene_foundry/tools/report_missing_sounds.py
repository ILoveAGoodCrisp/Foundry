"""Run the missing-sound report on demand for the current asset."""
from pathlib import Path

import bpy

from .. import foundry_output, utils
from ..game_capabilities import LEGACY_GAMES
from ..tags.export_sound_report import asset_tags, report_missing_sounds


def _asset_tag_base(settings, project):
    from ..export import _child_animation_parent_asset_path, _is_child_animation_export, _legacy_marker_asset_path

    data = Path(project.data_directory).resolve()
    folder = None
    if project.game in LEGACY_GAMES:
        folder = _legacy_marker_asset_path(settings, data_dir=data)
        if folder is None and (path := settings.id_data.nwo_export.legacy_asset_path.strip()):
            folder = Path(bpy.path.abspath(path))
    elif _is_child_animation_export(settings):
        folder = _child_animation_parent_asset_path(settings, data_dir=data)
    elif settings.sidecar_path.strip():
        folder = Path(settings.sidecar_path.strip()).parent

    if folder is not None:
        folder = (data / folder).resolve()
    if folder is None or folder == data or not folder.is_relative_to(data):
        raise ValueError('Open a Foundry asset in the current project to check for missing sounds')

    tags = Path(project.tags_directory).resolve()
    asset = (tags / folder.relative_to(data) / folder.name).resolve()
    if not asset.is_relative_to(tags):
        raise ValueError('The asset must be inside the current project tags folder')
    return asset


class NWO_OT_ReportMissingSounds(bpy.types.Operator):
    bl_idname = 'nwo.report_missing_sounds'
    bl_label = 'Report Missing Sounds'
    bl_description = 'Scan the current asset’s exported tags for missing sound references and list them in Foundry Output'

    @classmethod
    def poll(cls, context):
        return (context.scene is not None and not utils.get_scene_props().export_in_progress
                and utils.poll_project(cls))

    def execute(self, context):
        settings = utils.get_scene_props()
        project = utils.get_project(settings.scene_project, use_external=False)
        try:
            asset = _asset_tag_base(settings, project)
            if not asset_tags(project, asset):
                self.report({'WARNING'}, f'No exported tags found for {asset.name}')
                return {'CANCELLED'}
        except (OSError, ValueError) as error:
            self.report({'WARNING'}, str(error))
            return {'CANCELLED'}

        utils.clear_output()
        utils.show_output()
        output = foundry_output.OutputOperation('Missing Sound Report')
        return output.run(self._scan, project, asset, output)

    def _scan(self, project, asset, output):
        foundry_output.operation_stage('Scanning asset tags', 0.0, 0.98)
        try:
            # Cross-game exports write these generated tags beneath the asset folder.
            generated_tags = (path for name in ('effects', 'attachments')
                              for path in (asset.parent / name).rglob('*.*') if path.is_file())
            missing = report_missing_sounds(project, asset, generated_tags, cancel_requested=output.cancel_requested)
        except (OSError, ValueError) as error:
            self.report({'WARNING'}, str(error))
            return {'CANCELLED'}

        if missing:
            count = len({sound for sounds in missing.values() for sound in sounds})
            self.report({'WARNING'}, f'Missing sound tags ({count}). See Foundry Output for the list')
        else:
            message = 'No missing sound tags found'
            print(message)
            self.report({'INFO'}, message)
        return {'FINISHED'}
