"""Compare the selected Reach resource list with Tool's final scenario tag index."""
from dataclasses import dataclass
import os
from pathlib import Path, PureWindowsPath
import re

from .scenario_structure_inspection import RequiredResourceReport, check_required_resources


@dataclass(frozen=True)
class CacheResources:
    resources: RequiredResourceReport
    included: frozenset[str]
    completed_at: float | None
    message: str


def inspect(document, required, project):
    resources = check_required_resources(document, required)
    scenario = PureWindowsPath(document.path).as_posix().casefold()

    def unavailable(message):
        return CacheResources(resources, frozenset(), None, message)

    if not project:
        return unavailable('Select the project that owns this scenario to compare a cache build.')
    folder = Path(project) / 'reports' / Path(scenario).stem
    results = folder / 'cache_file_build_results.txt'
    index = folder / 'scenario_tags.txt'

    def snapshot():
        return tuple((s.st_size, s.st_mtime_ns) for s in (index.stat(), results.stat()))

    try:
        before = snapshot()
        latest_run = results.read_bytes().lower().rsplit(b'starting to build cache file', 1)[-1]
        if b'successfully built cache file.' not in (line.strip() for line in latest_run.splitlines()):
            return unavailable('Tool has no successful cache build in this report.')
        if before[0][1] > before[1][1]:
            return unavailable('The tag index is newer than the completed build report.')
        data = index.read_bytes()
        try:
            contents = data.decode('utf-8-sig')
        except UnicodeDecodeError:
            contents = data.decode('mbcs' if os.name == 'nt' else 'cp1252')
        names = set()
        for line in contents.splitlines():
            # The finished index contains a hexadecimal tag ID and a tag path.
            # cache_file_loaded_tags.txt also contains intermediate inputs.
            identifier, tab, path = line.partition('\t')
            if not tab or not re.fullmatch(r'[0-9a-fA-F]{8}', identifier) or not path:
                return unavailable('Tool’s final tag index is incomplete or unreadable.')
            names.add(PureWindowsPath(path).as_posix().casefold())
        if before != snapshot():
            return unavailable('Tool updated the report during inspection. Run the check again.')
    except FileNotFoundError:
        return unavailable('Build this scenario with Reach Tool to compare its final tag index.')
    except (OSError, UnicodeError) as exc:
        return unavailable(f'Could not read the cache build report. {exc}')

    scenarios = {name for name in names if name.endswith('.scenario')}
    if scenarios != {scenario}:
        return unavailable('The build report does not identify this scenario as its sole scenario tag.')
    return CacheResources(resources, frozenset(names.intersection(resources.assets)), before[1][1] / 1e9, '')
