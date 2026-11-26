from pathlib import Path, PureWindowsPath


def resolved_disk_path(path):
    """Resolve a path for comparisons without the Windows long-path prefix."""
    return without_windows_extended_prefix(Path(path).resolve())


def without_windows_extended_prefix(path):
    if not isinstance(path, PureWindowsPath):
        return path
    value = str(path)
    if value[:8].casefold() == '\\\\?\\unc\\':
        return Path('\\\\' + value[8:])
    if value.startswith('\\\\?\\'):
        ordinary = PureWindowsPath(value[4:])
        if ordinary.is_absolute() and len(ordinary.drive) == 2:
            return Path(ordinary)
    return path

