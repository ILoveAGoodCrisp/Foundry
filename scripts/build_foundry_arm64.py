"""Build Windows ARM64 wheels and package Foundry for both Windows architectures."""

import argparse
import os
from pathlib import Path
import re
import runpy
import shutil
import struct
import subprocess
import sys
import sysconfig
import tempfile
import tomllib
from zipfile import BadZipFile, ZipFile


ROOT = Path(__file__).resolve().parents[1]
ADDON = ROOT / 'blender/addons/io_scene_foundry'
X64_WHEELS = ('blam_tags', 'coacd', 'foundry_granny')
ARM64_WHEELS = ('blam_tags', 'foundry_granny')
CODEC_HELPER = 'foundry_granny_codec.exe'
BLENDER_PYTHON = (3, 13)
ARM_RUST_TARGET = 'aarch64-pc-windows-msvc'
WINDOWS_WHEELS = {'win_amd64': (0x8664, 'windows-x64'), 'win_arm64': (0xAA64, 'windows-arm64')}


def pe_machine(file):
    if file.read(2) != b'MZ':
        raise ValueError('Missing DOS header')
    file.seek(0x3c)
    offset, = struct.unpack('<I', file.read(4))
    file.seek(offset)
    signature, machine = struct.unpack('<4sH', file.read(6))
    if signature != b'PE\0\0':
        raise ValueError('Missing PE header')
    return machine


def select_wheels(directory, platform, versions=None, distributions=None):
    machine, _ = WINDOWS_WHEELS[platform]
    if distributions is None:
        distributions = ARM64_WHEELS if platform == 'win_arm64' else X64_WHEELS
    wheels = []
    for distribution in distributions:
        version = versions[distribution] if versions else '*'
        candidates = sorted(directory.glob(f'{distribution}-{version}-*-{platform}.whl'))
        if len(candidates) != 1:
            expected = distribution if version == '*' else f'{distribution}=={version}'
            raise ValueError(f'Expected one {expected} {platform} wheel in {directory}, found {len(candidates)}')
        wheel = candidates[0]
        _, python_tag, abi, _ = wheel.stem.rsplit('-', 3)
        version = re.fullmatch(r'cp(\d)(\d+)', python_tag)
        if not version:
            raise ValueError(f'{wheel.name}: expected a CPython wheel')
        major, minor = map(int, version.groups())
        if not (abi == 'abi3' and major == BLENDER_PYTHON[0] and minor <= BLENDER_PYTHON[1]
                or abi == python_tag and (major, minor) == BLENDER_PYTHON):
            raise ValueError(f'{wheel.name}: incompatible with Blender 5.3 Python 3.13')
        try:
            with ZipFile(wheel) as archive:
                binaries = [name for name in archive.namelist() if name.lower().endswith(('.pyd', '.dll'))]
                if not binaries:
                    raise ValueError('wheel contains no native binaries')
                for name in binaries:
                    with archive.open(name) as binary:
                        if pe_machine(binary) != machine:
                            raise ValueError(f'{name} was compiled for a different architecture')
        except (BadZipFile, ValueError, struct.error) as error:
            raise ValueError(f'{wheel.name}: {error}') from error
        wheels.append(wheel)
    return wheels


def wheel_versions(wheels):
    return {wheel.name.split('-')[0]: wheel.name.split('-')[1] for wheel in wheels}


def find_visual_studio(component):
    vswhere = Path(os.environ.get('ProgramFiles(x86)', r'C:\Program Files (x86)')) / 'Microsoft Visual Studio/Installer/vswhere.exe'
    install = subprocess.check_output([str(vswhere), '-latest', '-products', '*', '-requires',
        component, '-property', 'installationPath'], text=True).strip()
    if not install:
        raise ValueError(f'Install the Visual Studio component {component} and Windows SDK')
    return Path(install)


def check_rust_target():
    libdir = Path(subprocess.check_output(['rustc', '--print', 'target-libdir', '--target', ARM_RUST_TARGET],
                                         text=True).strip())
    if not any(libdir.glob('libstd-*.rlib')):
        raise ValueError(f'Missing the ARM64 Rust target. Run rustup target add {ARM_RUST_TARGET}.')


def stage_wheel(wheel, output):
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='staging-', dir=output) as directory:
        staged = Path(directory) / wheel.name
        shutil.copy2(wheel, staged)
        staged.replace(output / wheel.name)


def build_wheels(blam_tags, output, python_libs=None, distributions=ARM64_WHEELS):
    platform = sysconfig.get_platform()
    if platform not in {'win-arm64', 'win-amd64'} or sys.version_info[:2] != BLENDER_PYTHON:
        raise ValueError('Run the wheels command with Windows Python 3.13')
    x64_wheels = select_wheels(ADDON / 'wheels', 'win_amd64', distributions=ARM64_WHEELS)
    versions = wheel_versions(x64_wheels)
    cross_compile = platform == 'win-amd64'
    if cross_compile:
        find_visual_studio('Microsoft.VisualStudio.Component.VC.Tools.ARM64')

    with tempfile.TemporaryDirectory(prefix='foundry-arm64-wheels-') as directory:
        build = Path(directory)
        wheels = build / 'wheels'
        wheels.mkdir()
        ignore = shutil.ignore_patterns('.git', 'target', 'build', 'dist', '__pycache__')
        rust_projects = {}
        if 'blam_tags' in distributions:
            if blam_tags is None:
                blam_tags = next((path for path in (ROOT.parent / 'OtherProjects/blam-tags', ROOT.parent / 'blam-tags')
                                  if (path / 'blam-tags-py/Cargo.toml').is_file()), None)
            if blam_tags is None or not (blam_tags / 'blam-tags-py/Cargo.toml').is_file():
                raise ValueError('Point FoundryBlamTagsSource or --blam-tags at the blam-tags checkout used for the x64 wheel')
            shutil.copytree(blam_tags, build / 'blam-tags', ignore=ignore)
            rust_projects['blam_tags'] = build / 'blam-tags/blam-tags-py/Cargo.toml'
        if 'foundry_granny' in distributions:
            rust_projects['foundry_granny'] = ROOT / 'rust/granny_writer/Cargo.toml'

        if rust_projects:
            env = dict(os.environ, CARGO_TARGET_DIR=str(build / 'cargo-target'))
            target_args = ['--interpreter', sys.executable]
            if cross_compile:
                check_rust_target()
                if python_libs is None:
                    python_libs = build / 'python-import-libs'
                    python_libs.mkdir()
                elif not (python_libs / 'python3.lib').is_file():
                    raise ValueError(f'Missing the ARM64 CPython import library {python_libs / "python3.lib"}')
                # Maturin generates the stable-ABI import library for an empty directory.
                env.update(PYO3_CROSS='1', PYO3_CROSS_LIB_DIR=str(python_libs), PYO3_CROSS_PYTHON_VERSION='3.13')
                target_args = ['--target', ARM_RUST_TARGET]
            maturin = shutil.which('maturin')
            maturin_command = [maturin] if maturin else [sys.executable, '-m', 'maturin']
            for name, manifest in rust_projects.items():
                subprocess.run([*maturin_command, 'build', '--release', '--locked',
                                '--manifest-path', str(manifest), *target_args, '--out', str(wheels)],
                               cwd=manifest.parent, check=True, env=env)
                wheel, = select_wheels(wheels, 'win_arm64', versions, (name,))
                if name == 'blam_tags' and not cross_compile:
                    sys.path.insert(0, str(ROOT / 'blender'))
                    try:
                        from build_blam_tags import validate_wheel
                    finally:
                        sys.path.pop(0)
                    validate_wheel(wheel)
                stage_wheel(wheel, output)


def ensure_wheels(blam_tags, output, python_libs=None):
    x64_wheels = select_wheels(ADDON / 'wheels', 'win_amd64', distributions=ARM64_WHEELS)
    versions = wheel_versions(x64_wheels)
    missing = []
    for name in ARM64_WHEELS:
        try:
            select_wheels(output, 'win_arm64', versions, (name,))
        except ValueError as error:
            print(f'Building Windows ARM64 {name}. {error}', flush=True)
            missing.append(name)
    if missing:
        build_wheels(blam_tags, output, python_libs, missing)
        select_wheels(output, 'win_arm64', versions)
    else:
        print(f'Using the Windows ARM64 wheels in {output}', flush=True)


def build_codec_helper(output, build):
    install = find_visual_studio('Microsoft.VisualStudio.Component.VC.Tools.x86.x64')
    env = dict(os.environ, FOUNDRY_VCVARS=str(install / 'VC/Auxiliary/Build/vcvars64.bat'),
               FOUNDRY_GRANNY_SOURCE=str(ROOT / 'native/granny_codec.cpp'), FOUNDRY_GRANNY_OUTPUT=str(output))
    script = build / 'build_granny_codec.cmd'
    script.write_text('@echo off\ncall "%FOUNDRY_VCVARS%" >nul\nif errorlevel 1 exit /b 1\n'
        'cl /nologo /std:c++17 /W4 /EHsc /O2 /MT "%FOUNDRY_GRANNY_SOURCE%" /Fe:"%FOUNDRY_GRANNY_OUTPUT%"\n',
        encoding='ascii')
    subprocess.run(['cmd.exe', '/d', '/c', str(script)], cwd=build, env=env, check=True)


def package(blender, arm_wheel_directory, output, *, version=None, build_native=False):
    x64_wheels = select_wheels(ADDON / 'wheels', 'win_amd64')
    arm_wheels = select_wheels(arm_wheel_directory, 'win_arm64', wheel_versions(x64_wheels))
    build_extension = runpy.run_path(str(ROOT / 'blender/build/build_extension.py'))
    source_manifest = tomllib.loads((ADDON / 'blender_manifest.toml').read_text(encoding='utf-8'))
    build_features = build_extension['read_build_features'](ADDON)
    manifest = build_extension['render_manifest'](version or source_manifest['version'],
        [wheel.name for wheel in x64_wheels + arm_wheels], live_view=build_features['LIVE_VIEW'],
        mantini_standalone=build_features['MANTINI_STANDALONE'])
    platforms = ', '.join(f'"{platform}"' for _, platform in WINDOWS_WHEELS.values())
    manifest = manifest.replace('\nwheels = [', f'\nplatforms = [{platforms}]\n\nwheels = [', 1)

    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='foundry-windows-release-') as directory:
        build = Path(directory)
        staged = build / 'io_scene_foundry'
        shutil.copytree(ADDON, staged, ignore=shutil.ignore_patterns('__pycache__', 'wheels', '*.pyc', '*.blend[0-9]*'))
        shutil.copy2(ROOT / 'LICENSE', staged)
        shutil.copy2(ROOT / 'README.md', staged)
        (staged / 'blender_manifest.toml').write_text(manifest, encoding='utf-8', newline='\n')
        (staged / 'wheels').mkdir()
        for wheel in x64_wheels + arm_wheels:
            shutil.copy2(wheel, staged / 'wheels' / wheel.name)
        native = staged / 'native'
        native.mkdir(exist_ok=True)
        if build_native:
            capture_build = [sys.executable, str(ROOT / 'blender/build_game_view_capture.py'), '--output', str(native)]
            if not build_features['LIVE_VIEW']:
                capture_build.append('--window-guard-only')
            subprocess.run(capture_build, check=True)
            subprocess.run([sys.executable, str(ROOT / 'blender/build_crash_report.py'), '--output', str(native)], check=True)
        build_codec_helper(native / CODEC_HELPER, build)
        metadata = runpy.run_path(str(staged / 'build_metadata.py'))
        metadata['write_build_metadata'](staged)
        result = build / 'release'
        result.mkdir()
        blender_command = [str(blender), '--background', '--factory-startup', '--command', 'extension']
        archive = result / 'io_scene_foundry.zip'
        subprocess.run([*blender_command, 'build', '--source-dir', str(staged), '--output-filepath', str(archive),
                        '--valid-tags='], check=True)
        subprocess.run([*blender_command, 'server-generate', '--repo-dir', str(result), '--html'], check=True)
        shutil.copy2(archive, output / archive.name)
        shutil.copy2(result / 'index.html', output / 'index.html')
        shutil.copy2(result / 'index.json', output / 'index.json')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subcommands = parser.add_subparsers(dest='command', required=True)
    wheels = subcommands.add_parser('wheels', help='Build ARM64 wheels on Windows')
    ensure = subcommands.add_parser('ensure-wheels', help='Build ARM64 wheels when matching wheels are missing')
    for command in (wheels, ensure):
        command.add_argument('--blam-tags', help='Checkout used to build the x64 blam-tags wheel')
        command.add_argument('--python-libs', help='ARM64 CPython import libraries, or let Maturin generate them')
        command.add_argument('--output', type=Path, required=True)
    release = subcommands.add_parser('package', help='Build one extension ZIP for Windows x64 and ARM64')
    release.add_argument('--blender', default='blender', help='Blender executable or path (default: blender on PATH)')
    release.add_argument('--arm-wheels', type=Path, required=True)
    release.add_argument('--output', type=Path, required=True)
    release.add_argument('--version', help='Override the version from the source extension manifest')
    release.add_argument('--build-native', action='store_true', help='Rebuild the window and crash-report helpers')
    args = parser.parse_args()
    try:
        if args.command in {'wheels', 'ensure-wheels'}:
            build = build_wheels if args.command == 'wheels' else ensure_wheels
            blam_tags = Path(args.blam_tags).resolve() if args.blam_tags else None
            python_libs = Path(args.python_libs).resolve() if args.python_libs else None
            build(blam_tags, args.output.resolve(), python_libs)
        else:
            blender = shutil.which(args.blender)
            if blender is None:
                raise FileNotFoundError(f'Blender executable not found: {args.blender}')
            package(blender, args.arm_wheels.resolve(), args.output.resolve(),
                    version=args.version, build_native=args.build_native)
    except (BadZipFile, KeyError, OSError, ValueError, subprocess.CalledProcessError) as error:
        parser.exit(1, f'Foundry ARM64 build error: {error}\n')


if __name__ == '__main__':
    main()
