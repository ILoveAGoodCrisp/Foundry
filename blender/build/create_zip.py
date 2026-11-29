from fnmatch import fnmatchcase
from zipfile import ZipFile, ZIP_DEFLATED
import os
import re
import subprocess
import sys
from pathlib import Path

from build_extension import excluded_package_paths, read_build_features

def main():
    # Get relevant paths
    abs_file = Path(__file__).absolute()
    sln_dir_path = abs_file.parent.parent.parent
    extension_path = Path(sln_dir_path, "blender", "addons", "io_scene_foundry")

    # Background editing-kit jobs use the window guard even with Live View disabled.
    features = read_build_features(extension_path)
    live_view = features['LIVE_VIEW']
    excluded_paths = excluded_package_paths(live_view=live_view, mantini_standalone=features['MANTINI_STANDALONE'])
    capture_build = [sys.executable, str(sln_dir_path / 'blender/build_game_view_capture.py')]
    if not live_view:
        capture_build.append('--window-guard-only')
    subprocess.run(capture_build, check=True)
    subprocess.run([sys.executable, str(sln_dir_path / 'blender/build_crash_report.py')], check=True)

    # Store the package's build time, not a launch time or installed file mtime.
    sys.path.insert(0, str(extension_path))
    from build_metadata import package_build
    
    zip_path = Path(sln_dir_path, "site", "api", "v1", "extensions", "io_scene_foundry.zip")
    zip_dir = zip_path.parent
    
    if not zip_dir.exists():
        zip_dir.mkdir(parents=True, exist_ok=True)
    
    with package_build(extension_path), ZipFile(zip_path, mode='w', compression=ZIP_DEFLATED, compresslevel=9) as zip:
        zip.write(Path(sln_dir_path, "LICENSE"), Path("LICENSE"))
        zip.write(Path(sln_dir_path, "README.md"), Path("README.md"))

        for dir, dirs, files in os.walk(extension_path):
            dir_path = Path(dir)

            dirs[:] = [
                d for d in dirs
                if not d.startswith("_")
                and d != "__pycache__"
                and not any(fnmatchcase(f'/{(dir_path / d).relative_to(extension_path).as_posix()}/', pattern)
                            for pattern in excluded_paths)
            ]

            for file in files:
                file_path = dir_path / file

                if file_path.suffix == ".pyc" or re.search(r"\.blend\d+$", file, re.IGNORECASE):
                    continue

                relative_path = file_path.relative_to(extension_path)
                if any(fnmatchcase('/' + relative_path.as_posix(), pattern) for pattern in excluded_paths):
                    continue
                archive_path = Path("io_scene_foundry") / relative_path
                zip.write(file_path, archive_path)
                
    print(f"Zipped Blender Extension to {zip_path}")

if __name__ == "__main__":
    main()
