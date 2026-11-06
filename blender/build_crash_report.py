"""Build the x64 and x86 editing-kit crash helpers with MSVC and the Windows SDK."""
from pathlib import Path
import os
import subprocess
import tempfile


def build(output=None, arch='all', test=False):
    root = Path(__file__).resolve().parent.parent
    vswhere = Path(os.environ.get('ProgramFiles(x86)', r'C:\Program Files (x86)')) / 'Microsoft Visual Studio/Installer/vswhere.exe'
    install = subprocess.check_output([str(vswhere), '-latest', '-products', '*', '-requires',
        'Microsoft.VisualStudio.Component.VC.Tools.x86.x64', '-property', 'installationPath'], text=True).strip()
    if not install:
        raise RuntimeError('Install the Visual Studio C++ desktop tools and Windows SDK')
    output = Path(output).resolve() if output else root / 'blender/addons/io_scene_foundry/native'
    output.mkdir(exist_ok=True, parents=True)
    build_root = root / 'output/crash-report-build'
    build_root.mkdir(exist_ok=True, parents=True)
    fixture_root = root / 'output/crash-report-fixtures'
    if test:
        fixture_root.mkdir(exist_ok=True, parents=True)
    for target in (('x64', 'x86') if arch == 'all' else (arch,)):
        suffix = '_x86' if target == 'x86' else ''
        compiler_target = 'x64_x86' if target == 'x86' else 'x64'
        with tempfile.TemporaryDirectory(prefix='build-', dir=build_root) as temp:
            script = Path(temp) / 'build.cmd'
            fixture = fixture_root / f'crash_fixture{suffix}.exe'
            script.write_text(f'@echo off\ncall "{install}\\VC\\Auxiliary\\Build\\vcvarsall.bat" {compiler_target} >nul\n'
                'if errorlevel 1 exit /b 1\n'
                f'cl /nologo /std:c++17 /EHsc /O2 /MT /W4 /DUNICODE /D_UNICODE '
                f'"{root / "native/crash_report/main.cpp"}" '
                f'/Fe:"{output / ("foundry_crash_report" + suffix + ".exe")}" /link dbghelp.lib\n'
                'if errorlevel 1 exit /b 1\n'
                + (f'cl /nologo /std:c++17 /EHsc /Od /Z7 /MT /W4 /DUNICODE /D_UNICODE '
                   f'"{root / "native/crash_report/fixture.cpp"}" /Fe:"{fixture}" '
                   f'/link /DEBUG /INCREMENTAL:NO /PDB:"{fixture.with_suffix(".pdb")}"\n' if test else ''), encoding='utf-8')
            subprocess.run(['cmd.exe', '/d', '/c', str(script)], cwd=temp, check=True)


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', type=Path)
    parser.add_argument('--arch', choices=('all', 'x64', 'x86'), default='all')
    parser.add_argument('--test', action='store_true', help='Also build the crash regression fixtures')
    args = parser.parse_args()
    build(args.output, args.arch, args.test)
