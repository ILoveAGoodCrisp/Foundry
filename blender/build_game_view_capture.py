"""Build the Windows capture helper with the installed MSVC and Windows SDK."""
from pathlib import Path
import os
import shutil
import subprocess
import tempfile


def build(output=None, *, test=False, profile=False, probe=False, arch='all', window_guard_only=False):
    if window_guard_only:
        if arch == 'x86' or test or profile or probe:
            raise ValueError('The window guard is an x64 build with no capture options')
        arch = 'x64'
    if arch == 'all':
        for target in ('x64', 'x86'):
            build(output, test=test, profile=profile, probe=probe, arch=target)
        return
    root = Path(__file__).resolve().parent.parent
    vswhere = Path(os.environ.get('ProgramFiles(x86)', r'C:\Program Files (x86)')) / 'Microsoft Visual Studio/Installer/vswhere.exe'
    install = subprocess.check_output([str(vswhere), '-latest', '-products', '*', '-requires',
        'Microsoft.VisualStudio.Component.VC.Tools.x86.x64', '-property', 'installationPath'], text=True).strip()
    if not install:
        raise RuntimeError('Install the Visual Studio C++ desktop tools and Windows SDK')
    if (profile or probe) and output is None:
        raise ValueError('Profiling builds require a separate --output directory')
    output = Path(output).resolve() if output else root / 'blender/addons/io_scene_foundry/native'
    output.mkdir(exist_ok=True, parents=True)
    build_root = root / 'output/game-view-build'
    build_root.mkdir(parents=True, exist_ok=True)
    suffix='_x86' if arch=='x86' else ''
    vcvars='vcvars32.bat' if arch=='x86' else 'vcvars64.bat'
    hook_sources = ' '.join(f'"{root / "native/game_view_capture/vendor/minhook/src" / name}"'
                            for name in ('buffer.c', 'hook.c', 'trampoline.c', f'hde/hde{32 if arch=="x86" else 64}.c'))
    with tempfile.TemporaryDirectory(prefix='capture-', dir=build_root) as temp:
        # A fixed batch file handles the compiler environment. All paths are quoted.
        script = Path(temp) / 'build.cmd'
        setup = (
            f'@echo off\ncall "{install}\\VC\\Auxiliary\\Build\\{vcvars}" >nul\n'
            'if errorlevel 1 exit /b 1\n'
        )
        if arch == 'x64' and not (profile or probe):
            setup += (
                'cl /nologo /std:c++20 /EHsc /O2 /MT /W4 '
                f'"{root / "native/game_view_capture/window_guard.cpp"}" '
                f'/Fe:"{output / "foundry_game_window_guard.exe"}" /link user32.lib\n'
                'if errorlevel 1 exit /b 1\n'
            )
        capture = '' if window_guard_only else (
            'cl /nologo /std:c++20 /EHsc /O2 /MT /W4 '
            f'"{root / "native/game_view_capture/main.cpp"}" '
            f'/Fe:"{output / ("foundry_game_capture"+suffix+".exe")}" '
            '/link d3d11.lib dxgi.lib dwmapi.lib windowsapp.lib user32.lib\n'
            'if errorlevel 1 exit /b 1\n'
            f'cl /nologo /std:c++20 /EHsc /O2 /MT /W4 /LD {"/DFOUNDRY_CAPTURE_PROFILE=1" if profile else ""} {"/DFOUNDRY_CAPTURE_PROBE=1" if probe else ""} "{root / "native/game_view_capture/depth.cpp"}" {hook_sources} '
            f'/Fe:"{output / ("foundry_game_depth_v8"+suffix+".dll")}" /link d3d11.lib d3dcompiler.lib dxgi.lib user32.lib\n'
            + ('if errorlevel 1 exit /b 1\n'
            f'cl /nologo /std:c++20 /EHsc /O2 /MT /W4 /LD "{root / "native/game_view_capture/gpu_reader.cpp"}" '
            f'/Fe:"{output / "foundry_game_gpu.dll"}" /link /IMPLIB:"{Path(temp) / "foundry_game_gpu.lib"}" d3d11.lib dxgi.lib opengl32.lib user32.lib\n' if arch=='x64' else '')
            + (f'if errorlevel 1 exit /b 1\ncl /nologo /std:c++20 /EHsc /O2 /MT /W4 "{root / "native/game_view_capture/profile_test.cpp"}" '
               f'/Fe:"{output / ("profile_test"+suffix+".exe")}"\n'
               f'if errorlevel 1 exit /b 1\n"{output / ("profile_test"+suffix+".exe")}"\n'
               f'if errorlevel 1 exit /b 1\ncl /nologo /std:c++20 /EHsc /O2 /MT /W4 "{root / "native/game_view_capture/masks_test.cpp"}" '
               f'/Fe:"{output / ("masks_test"+suffix+".exe")}" /link d3d11.lib d3dcompiler.lib\n'
               f'if errorlevel 1 exit /b 1\n"{output / ("masks_test"+suffix+".exe")}"\n'
               f'if errorlevel 1 exit /b 1\ncl /nologo /std:c++20 /EHsc /O2 /MT /W4 "{root / "native/game_view_capture/scale_test.cpp"}" '
               f'/Fe:"{output / ("scale_test"+suffix+".exe")}" /link d3d11.lib d3dcompiler.lib\n'
               f'if errorlevel 1 exit /b 1\n"{output / ("scale_test"+suffix+".exe")}"\n'
               f'if errorlevel 1 exit /b 1\ncl /nologo /std:c++20 /EHsc /O2 /MT /W4 /LD "{root / "native/game_view_capture/gpu_fixture.cpp"}" '
               f'/Fe:"{output / ("gpu_fixture"+suffix+".dll")}" /link /IMPLIB:"{Path(temp) / "gpu_fixture.lib"}" d3d11.lib d3dcompiler.lib dxgi.lib\n' if test else '')
        )
        script.write_text(setup + capture, encoding='utf-8')
        subprocess.run(['cmd.exe', '/d', '/c', str(script)], cwd=temp, check=True)
    if window_guard_only:
        print(output / 'foundry_game_window_guard.exe')
    else:
        shutil.copyfile(root/'native/game_view_capture/vendor/minhook/LICENSE.txt', output/'foundry_game_depth.LICENSE.txt')
        print(output / ('foundry_game_capture'+suffix+'.exe'))


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', type=Path, help='Optional development build directory')
    parser.add_argument('--test', action='store_true', help='Run the D3D11 mask replay regression test')
    parser.add_argument('--profile', action='store_true', help='Enable opt-in native CPU timing (requires --output)')
    parser.add_argument('--probe', action='store_true', help='Inspect camera buffers in owned development sessions (requires --output)')
    parser.add_argument('--arch', choices=('all','x64','x86'), default='all', help='Helper architectures to build')
    parser.add_argument('--window-guard-only', action='store_true', help='Build only the window guard used by background editing-kit tools')
    args=parser.parse_args()
    build(args.output, test=args.test, profile=args.profile, probe=args.probe, arch=args.arch,
          window_guard_only=args.window_guard_only)
