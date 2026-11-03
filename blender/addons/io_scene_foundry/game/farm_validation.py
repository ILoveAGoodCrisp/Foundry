"""Read-only lightmap validation for the instance imposter farm."""
from dataclasses import dataclass
from pathlib import Path
import re

from ..tags.backend import TagDocument, read_only_tags


@dataclass(frozen=True)
class BspValidation:
    index: int
    name: str
    error: str = ''


def source_bsp(path, directory):
    relative = Path(path).resolve().relative_to(Path(directory).resolve())
    match = re.fullmatch(r'bsp(\d+)', relative.parts[0], re.I)
    if len(relative.parts) < 2 or match is None:
        raise ValueError(f'Source is not inside a BSP directory: {relative}')
    return int(match[1])


def validate_bsps(scenario, tags, game, selected=None):
    """Follow actual lightmap references; never guess a tag from a BSP filename.

    H3/ODST have separate per-pixel/per-vertex lists. Later games have one list.
    The data tag's BSP index identifies its owner, including sparse references.
    """
    wanted = None if selected is None else {index for index, _ in selected}
    results = []
    with read_only_tags(), TagDocument(scenario, tags_root=tags, game=game, must_exist=True) as doc:
        bsps = [(i, doc.reference(row, 'structure bsp'))
                for i, row in enumerate(doc.block(doc.tag.root(), 'structure bsps'))
                if wanted is None or i in wanted]
        lightmaps, lightmap_error = {}, ''
        reference = doc.reference(doc.tag.root(), 'new lightmaps')
        if reference is None:
            lightmap_error = 'Scenario has no lightmap reference; lightmap the BSP first'
        else:
            try:
                with TagDocument(reference, tags_root=tags, game=game, must_exist=True) as lightmap:
                    for name in ('lightmap BSP references', 'per-pxiel lightmap BSPs', 'per-vertex lightmap BSPs'):
                        field = lightmap.tag.root().field(name)
                        if field is None:
                            continue
                        for row_index, row in enumerate(field.as_block()):
                            ref = lightmap.reference(row, 'lightmap bsp data reference')
                            if ref is None:
                                continue
                            try:
                                with TagDocument(ref, tags_root=tags, game=game, must_exist=True) as data:
                                    root = data.tag.root()
                                    index = int(data.value(root, 'bsp reference index'))
                                    checksum_name = ('Checksum from Structure BSP' if game in {'halo4', 'halo2a'}
                                                     else 'structure BSP import checksum')
                                    checksum = int(data.value(root, checksum_name)) & 0xffffffff
                                    lightmaps.setdefault(index, []).append((checksum, ''))
                            except Exception as exc:
                                lightmaps.setdefault(row_index, []).append((None,
                                    f'Cannot read {ref.ShortNameWithExtension}: {exc}'))
            except Exception as exc:
                lightmap_error = f'Cannot read the scenario lightmap: {exc}'

        for index, ref in bsps:
            name = ref.ShortName if ref is not None else f'BSP {index}'
            error = lightmap_error
            try:
                if ref is None:
                    raise ValueError('Scenario has no structure BSP reference')
                with TagDocument(ref, tags_root=tags, game=game, must_exist=True) as bsp:
                    checksum = int(bsp.value(bsp.tag.root(), 'import info checksum')) & 0xffffffff
                if not error:
                    candidates = lightmaps.get(index, ())
                    if not candidates:
                        error = 'No referenced scenario_lightmap_bsp_data tag; lightmap the BSP first'
                    elif not any(value == checksum for value, _ in candidates):
                        values = [str(value) for value, _ in candidates if value is not None]
                        error = (f'Lightmap checksum {", ".join(values)} does not match BSP checksum {checksum}; '
                                 'lightmap the BSP again') if values else candidates[0][1]
            except Exception as exc:
                error = f'Cannot validate the structure BSP: {exc}'
            results.append(BspValidation(index, name, error))
        present = {item.index for item in results}
        for index, name in selected or ():
            if index not in present:
                results.append(BspValidation(index, name, 'BSP no longer exists in the scenario'))
    return tuple(results)
