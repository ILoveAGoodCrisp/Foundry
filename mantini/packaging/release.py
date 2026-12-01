"""Build and verify the Windows Foundry extension ZIP with Mantini included."""

from pathlib import Path
import runpy
import subprocess
import sys
from zipfile import ZipFile
from zlib import crc32

from prepare import build

ROOT = Path(__file__).resolve().parents[2]
ADDON = ROOT / 'blender/addons/io_scene_foundry'
BUNDLE = ADDON / 'resources/Mantini'
ARCHIVE = ROOT / 'site/api/v1/extensions/io_scene_foundry.zip'


def bundle_files(bundle):
    required = (
        'Mantini.exe',
        'build-manifest.json',
        'runtime/python313.dll',
        'runtime/PySide6/plugins/platforms/qwindows.dll',
    )
    missing = [name for name in required if not (bundle / name).is_file()]
    if not any((bundle / 'runtime/blam_tags').glob('*.pyd')):
        missing.append('native blam-tags module')
    if missing:
        raise ValueError('Incomplete Mantini bundle. Missing ' + ', '.join(missing))
    return [path for path in bundle.rglob('*') if path.is_file()]


def verify_archive(archive, addon, files):
    with ZipFile(archive) as package:
        for path in files:
            name = 'io_scene_foundry/' + path.relative_to(addon).as_posix()
            try:
                entry = package.getinfo(name)
            except KeyError as error:
                raise ValueError(f'Mantini file missing from the Foundry ZIP: {name}') from error
            if entry.file_size != path.stat().st_size or entry.CRC != crc32(path.read_bytes()):
                raise ValueError(f'Mantini file differs from the staged build: {name}')


def main():
    if not runpy.run_path(str(ADDON / 'features.py'))['MANTINI_STANDALONE']:
        raise SystemExit('Foundry builds currently exclude Mantini. Use mantini/build.ps1 for a standalone build.')
    build(('--bundle',))
    files = bundle_files(BUNDLE)
    subprocess.run([sys.executable, str(ROOT / 'blender/build/create_zip.py')], check=True, cwd=ROOT)
    verify_archive(ARCHIVE, ADDON, files)
    print(f'Verified {len(files)} Mantini files in {ARCHIVE}')


if __name__ == '__main__':
    main()
