"""Launch the standalone Mantini editor without activating its retired N panel."""
from pathlib import Path
import subprocess

import bpy

from .. import utils

SUPPORTED_GAMES = frozenset({'halo2', 'halo3', 'halo3odst', 'reach', 'halo4', 'halo2a'})


def executable_path():
    addon = Path(__file__).resolve().parents[1]
    bundled = addon / 'resources/Mantini'
    if (bundled / 'Mantini.exe').is_file() and (bundled / 'runtime').is_dir():
        return bundled / 'Mantini.exe'

    source = addon.parents[2] / 'mantini'
    if (source / 'pyproject.toml').is_file():
        built = source / 'dist/Mantini'
        if (built / 'Mantini.exe').is_file() and ((built / 'runtime').is_dir() or (built / '_internal').is_dir()):
            return built / 'Mantini.exe'
        raise FileNotFoundError('Build Mantini with mantini/build.ps1 before launching from a Foundry checkout.')

    raise FileNotFoundError('Mantini is missing from this Foundry installation. Reinstall the Foundry extension.')


def launch_arguments(executable, project):
    args = [str(executable)]
    if project is None or project.game not in SUPPORTED_GAMES:
        return args
    args.extend(['--project', str(project.project_path), '--game', project.game,
                 '--project-name', project.name,
                 '--tags', str(project.tags_directory), '--data', str(project.data_directory)])
    return args


class NWO_OT_LaunchMantini(bpy.types.Operator):
    bl_idname = 'nwo.launch_mantini'
    bl_label = 'Launch Mantini'
    bl_description = ("Open Mantini with this scene's editing kit and tags/data directories when supported. "
                      "Mantini launches and controls its own TagTest session")
    bl_options = {'INTERNAL'}

    def execute(self, context):
        try:
            executable = executable_path()
            args = launch_arguments(executable, utils.get_project())
            subprocess.Popen(args, cwd=str(executable.parent))
        except (OSError, ValueError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        self.report({'INFO'}, 'Opened standalone Mantini')
        return {'FINISHED'}
