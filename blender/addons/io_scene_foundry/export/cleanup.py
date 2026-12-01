"""Remove stale intermediates only inside explicitly owned export directories."""
from pathlib import Path

from ..path_utils import resolved_disk_path


ANIMATION_EXTENSIONS = {'.jma', '.jmm', '.jmt', '.jmz', '.jmo', '.jmr', '.jmrx', '.jmw', '.jmv', '.jmh'}


def prune_animation_variants(asset_path, written_paths):
    """A single clip owns its format variants, but not other clips' sources."""
    written = [Path(path) for path in written_paths if Path(path).suffix.lower() in ANIMATION_EXTENSIONS]
    directories = {path.parent for path in written}
    expected = set(written)
    for directory in directories:
        stems = {path.stem.casefold() for path in written if path.parent == directory}
        expected.update(path for path in directory.iterdir() if path.stem.casefold() not in stems)
    return prune_intermediates(asset_path, expected, {directory: ANIMATION_EXTENSIONS for directory in directories})


def prune_intermediates(asset_path, expected_paths, directories):
    """Compare complete inventories, never just the files written this run.

    Directories map to permitted extensions and are scanned non-recursively so
    child assets and source files cannot accidentally become cleanup candidates.
    """
    root = resolved_disk_path(asset_path)
    expected = {str(resolved_disk_path(path)).casefold() for path in expected_paths}
    removed = []
    for directory, extensions in directories.items():
        directory = Path(directory)
        if directory.is_symlink() or not resolved_disk_path(directory).is_relative_to(root):
            continue
        if not directory.is_dir():
            continue
        for path in directory.iterdir():
            if path.is_symlink() or not path.is_file() or path.suffix.lower() not in extensions:
                continue
            resolved = resolved_disk_path(path)
            if not resolved.is_relative_to(root) or str(resolved).casefold() in expected:
                continue
            path.unlink()
            removed.append(path)
            print(f'--- Removed unused intermediate: {path}')
    return removed
