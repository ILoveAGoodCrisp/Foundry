"""Build with: .venv/Scripts/python packaging/build.py (from mantini/)."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
REPO = ROOT.parent


def main():
    parser = argparse.ArgumentParser(description='Build the portable Mantini application.')
    parser.add_argument('--bundle', action='store_true', help='Stage Mantini in Foundry resources for the extension ZIP')
    args = parser.parse_args()
    dist = REPO / 'blender/addons/io_scene_foundry/resources' if args.bundle else ROOT / 'dist'
    console = os.environ.get('MANTINI_CONSOLE') == '1'
    if args.bundle and console:
        parser.error('--bundle needs the Mantini GUI build. Unset MANTINI_CONSOLE.')
    name = 'MantiniConsole' if console else 'Mantini'

    subprocess.run([sys.executable, str(ROOT / 'packaging/extract.py'), '--check'], check=True)
    import blam_tags  # Fail early if the local native wheel has not been installed.
    import PySide6
    source = REPO / 'blender/addons/io_scene_foundry/tags/definitions'
    destination = ROOT / 'src/foundry_runtime/tags/definitions'
    if not source.is_dir():
        raise SystemExit('Stage Foundry tag definitions with blender/build_blam_tags.py first.')
    manifest = {}
    for path in source.rglob('*.json'):
        relative = path.relative_to(source)
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)
        manifest[relative.as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    for profile in ('halo2_mcc', 'halo3_mcc', 'halo3odst_mcc', 'haloreach_mcc', 'halo4_mcc', 'halo2amp_mcc'):
        if not (destination / profile / '_meta.json').is_file():
            raise SystemExit(f'Missing tag metadata for {profile}')
    # A developer's PATH can contain an unrelated ICU (e.g. Poppler). Qt uses
    # Windows' unversioned ICU API; bundling the other DLL breaks QtCore at load.
    # Resolve native dependencies only from this environment and Windows.
    environment = os.environ.copy()
    windows = Path(environment.get('SystemRoot', 'C:/Windows'))
    environment['PATH'] = os.pathsep.join(map(str, (
        Path(sys.executable).parent, Path(sys.base_prefix), windows / 'System32', windows)))
    subprocess.run([sys.executable, '-m', 'PyInstaller', '--noconfirm', '--clean',
        '--distpath', str(dist), '--workpath', str(ROOT / 'build'),
        str(ROOT / 'packaging/Mantini.spec')], check=True, cwd=ROOT, env=environment)
    output = dist / name
    shutil.copy2(REPO / 'LICENSE', output / 'LICENSE.txt')
    shutil.copy2(ROOT / 'packaging/README.txt', output / 'README.txt')
    shutil.copy2(ROOT / 'packaging/THIRD_PARTY_NOTICES.txt', output)
    (output / 'build-manifest.json').write_text(json.dumps({
        'python': sys.version, 'qt': PySide6.__version__,
        'source': json.loads((ROOT / 'packaging/source-manifest.json').read_text()),
        'schemas': manifest}, indent=2) + '\n')
    print('Built ' + str(output / (name + '.exe')))


if __name__ == '__main__':
    main()
