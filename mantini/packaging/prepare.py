"""Prepare the pinned Python environment and build Mantini from source."""

import os
from pathlib import Path
import subprocess
import sys
import tomllib

ROOT = Path(__file__).resolve().parents[1]
WHEELS = ROOT.parent / 'blender/addons/io_scene_foundry/wheels'


def build(args=()):
    venv = ROOT / '.venv'
    python = venv / 'Scripts/python.exe'
    wheels = sorted(WHEELS.glob('blam_tags-*-win_amd64.whl'))
    if len(wheels) != 1:
        raise SystemExit('Stage exactly one Windows x64 Foundry blam-tags wheel first.')
    project = tomllib.loads((ROOT / 'pyproject.toml').read_text(encoding='utf-8'))['project']
    requirements = [*project['dependencies'], *project['optional-dependencies']['build']]
    temp = ROOT / '.tmp'
    temp.mkdir(exist_ok=True)
    environment = {**os.environ, 'TEMP': str(temp), 'TMP': str(temp)}
    environment.setdefault('PYINSTALLER_CONFIG_DIR', str(temp / 'pyinstaller-cache'))
    if not python.is_file():
        if sys.version_info[:2] != (3, 13):
            raise SystemExit('Use Python 3.13 to create the Mantini build environment.')
        subprocess.run([sys.executable, '-m', 'venv', str(venv)], check=True, env=environment)
    pip = [str(python), '-m', 'pip', 'install', '--disable-pip-version-check']
    subprocess.run([*pip, *requirements], check=True, env=environment)
    subprocess.run([*pip, '--no-index', '--force-reinstall', str(wheels[0])], check=True, env=environment)
    subprocess.run([str(python), str(ROOT / 'packaging/build.py'), *args], check=True, env=environment)


if __name__ == '__main__':
    build(sys.argv[1:])
