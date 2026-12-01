# Portable, inspectable folder build. Qt libraries/plugins stay beside the exe.
from pathlib import Path
import os
import json
from PyInstaller.utils.hooks import copy_metadata

root = Path(SPECPATH).parent
console = os.environ.get('MANTINI_CONSOLE') == '1'
name = 'MantiniConsole' if console else 'Mantini'
manifest = json.loads((root / 'packaging/source-manifest.json').read_text())
# Include the complete extracted closure, including lazy native operations that
# the offline editor does not call yet. Discovery before Analysis cannot rely
# on pathex having been applied to the packager's own sys.path.
hidden = [path.removeprefix('src/').removesuffix('.py').replace('/', '.') for path in manifest]
hidden += ['blam_tags']
data = [(str(root / 'src/foundry_runtime/tags/definitions'), 'foundry_runtime/tags/definitions')]
data += copy_metadata('PySide6-Essentials') + copy_metadata('shiboken6') + copy_metadata('blam-tags')
a = Analysis([str(root / 'packaging/entry.py')], pathex=[str(root / 'src')],
             binaries=[], datas=data, hiddenimports=hidden, hookspath=[], hooksconfig={},
             runtime_hooks=[], excludes=['bpy', 'gpu', 'blf', 'mathutils', 'io_scene_foundry'],
             noarchive=False)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name=name, debug=False,
          bootloader_ignore_signals=False, strip=False, upx=False, console=console,
          contents_directory='runtime',
          disable_windowed_traceback=False)
coll = COLLECT(exe, a.binaries, a.datas, strip=False, upx=False, name=name)
