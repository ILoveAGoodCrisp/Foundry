"""Launch the standalone Mantini editor without activating its retired N panel."""
from pathlib import Path
import subprocess

import bpy

from .. import utils

SUPPORTED_GAMES = frozenset({'halo2', 'halo3', 'halo3odst', 'reach', 'halo4', 'halo2a'})


def executable_path(configured=''):
    if configured:
        path = Path(bpy.path.abspath(configured)).expanduser()
        if not path.is_file() or path.suffix.lower() != '.exe':
            raise ValueError('Set Mantini Path to Mantini.exe in Foundry preferences → Halo Tools')
        return path.resolve()
    addon = Path(__file__).resolve().parents[1]
    candidates = (
        addon.parents[2] / 'mantini/dist/Mantini/Mantini.exe',
        addon / 'mantini/Mantini.exe',
    )
    for path in candidates:
        if path.is_file():
            return path.resolve()
    raise ValueError('Build the standalone Mantini app or set Mantini Path in Foundry preferences → Halo Tools')


def launch_arguments(executable, project):
    args = [str(executable)]
    if project is None:
        return args
    if project.game not in SUPPORTED_GAMES:
        raise ValueError('Mantini supports H2, H3, ODST, Reach, H4 and H2AMP. Select one of those projects first.')
    args.extend(['--project', str(project.project_path), '--game', project.game,
                 '--project-name', project.name,
                 '--tags', str(project.tags_directory), '--data', str(project.data_directory)])
    return args


class NWO_OT_LaunchMantini(bpy.types.Operator):
    bl_idname = 'nwo.launch_mantini'
    bl_label = 'Launch Mantini'
    bl_description = ('Open the standalone Mantini application with this scene’s editing kit and tags/data directories. '
                      'The app remembers its own light/dark theme and can launch a separate Reach TagTest for preview playback; '
                      'it does not attach to Blender’s running TagTest session')
    bl_options = {'REGISTER'}

    def execute(self, context):
        try:
            executable = executable_path(utils.get_prefs().mantini_path)
            args = launch_arguments(executable, utils.get_project())
            subprocess.Popen(args, cwd=str(executable.parent))
        except (OSError, ValueError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        self.report({'INFO'}, 'Opened standalone Mantini')
        return {'FINISHED'}
