"""Persist incomplete BSP coverage for scenario authoring imported into Blender."""
import json
from pathlib import Path

from .exceptions import ExportCancelled


def record_reach_authoring_import(settings, source, missing_by_owner):
    if not missing_by_owner:
        return
    imports = json.loads(settings.reach_partial_authoring_imports or '{}')
    source_key = Path(source).as_posix().casefold()
    incomplete = imports.get(source_key, {})
    for owner, missing in missing_by_owner.items():
        if missing:
            incomplete[owner] = missing
        else:
            incomplete.pop(owner, None)
    if incomplete:
        imports[source_key] = incomplete
    else:
        imports.pop(source_key, None)
    settings.reach_partial_authoring_imports = json.dumps(imports) if imports else ''


def clear_reach_authoring_coverage(settings, owners, sources=None):
    imports = json.loads(settings.reach_partial_authoring_imports or '{}')
    remaining = {}
    for source, incomplete in imports.items():
        if sources is None or source.replace('\\', '/').removesuffix('.scenario') in sources:
            for owner in owners:
                incomplete.pop(owner, None)
        if incomplete:
            remaining[source] = incomplete
    settings.reach_partial_authoring_imports = json.dumps(remaining) if remaining else ''


def require_reach_authoring_coverage(settings, *, owners=None):
    imports = json.loads(getattr(settings, 'reach_partial_authoring_imports', '') or '{}')
    missing_bsps = {name for source in imports.values() for owner, missing in source.items()
                    if (owners is None or owner in owners) and getattr(settings, owner, False) for name in missing}
    if missing_bsps:
        names = ', '.join(sorted(missing_bsps, key=str.casefold))
        raise ExportCancelled(f'Whole-scenario authoring is missing imported Reach BSPs ({names}). '
                              'Import all BSPs for the affected authoring lists before exporting them.')
