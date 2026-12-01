"""Build-time provenance shared by packaging and the editor launcher."""
from datetime import datetime, timezone
from contextlib import contextmanager
import json
import os
from pathlib import Path
import tomllib

FILENAME = 'build_metadata.json'


@contextmanager
def package_build(addon_root):
    """Only retain a new timestamp if the surrounding packaging step succeeds."""
    path = Path(addon_root) / FILENAME
    previous = path.read_bytes() if path.exists() else None
    write_build_metadata(addon_root)
    try:
        yield
    except BaseException:
        if previous is None:
            path.unlink(missing_ok=True)
        else:
            path.write_bytes(previous)
        raise


def write_build_metadata(addon_root, *, built_at=None):
    root = Path(addon_root)
    if built_at is None:
        epoch = os.environ.get('SOURCE_DATE_EPOCH')
        built_at = datetime.fromtimestamp(int(epoch), timezone.utc) if epoch else datetime.now(timezone.utc)
    if built_at.tzinfo is None:
        raise ValueError('The Foundry build timestamp must include a timezone')
    manifest = tomllib.loads((root / 'blender_manifest.toml').read_text(encoding='utf-8'))
    metadata = dict(schema=1, version=manifest['version'],
                    built_at=built_at.astimezone(timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z'))
    destination = root / FILENAME
    temporary = destination.with_suffix('.json.tmp')
    temporary.write_text(json.dumps(metadata, indent=2) + '\n', encoding='utf-8')
    temporary.replace(destination)
    return metadata


def read_build_time(addon_root=None):
    root = Path(addon_root) if addon_root is not None else Path(__file__).resolve().parent
    path = root / FILENAME
    if not path.exists():
        return None  # An unpackaged source checkout must not invent a build date.
    metadata = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(metadata, dict) or metadata.get('schema') != 1:
        raise ValueError('Unsupported Foundry build metadata')
    timestamp = metadata.get('built_at')
    if not isinstance(timestamp, str):
        raise ValueError('Foundry build metadata is missing its timestamp')
    value = datetime.fromisoformat(timestamp.replace('Z', '+00:00'))
    if value.tzinfo is None:
        raise ValueError('Foundry build metadata is missing its timezone')
    return value.astimezone(timezone.utc)


def display_date_time(value):
    """Native-width, English build fields, independent of the user's locale."""
    value = value.astimezone(timezone.utc)
    months = ('Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec')
    return f'{months[value.month - 1]} {value.day:2d} {value.year:04d}', value.strftime('%H:%M:%S')
