"""Resolve Foundry prefabs and apply placements to the original loose BSP."""
from __future__ import annotations

from dataclasses import asdict, dataclass
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory, NamedTemporaryFile
import warnings
import zlib

from .backend import TagDocument

PREFAB_GAMES = frozenset({'halo2', 'halo3', 'halo3odst', 'reach'})
DEFINITIONS = Path(__file__).parent / 'definitions'
SCHEMA = DEFINITIONS / 'halo4_mcc/prefab.json'
BSP = '.scenario_structure_bsp'


def _path(root, path, extension):
    root = Path(root).resolve()
    path = (root / path).resolve()
    if not path.is_relative_to(root) or path.suffix.lower() != extension:
        raise ValueError(f'Expected a {extension} file within {root}, got {path}')
    return path


def write_wrapper(path, bsp_path, tags_root):
    """Write a single sbsp reference using the self-describing prfb format, even in H2."""
    import blam_tags
    root = Path(tags_root).resolve()
    path = _path(root, path, '.prefab')
    bsp_path = _path(root, bsp_path, BSP)
    if not bsp_path.is_file():
        raise FileNotFoundError(bsp_path)
    tag = blam_tags.TagFile.new(SCHEMA)
    tag.root().field('bsp reference').set((
        blam_tags.parse_group_tag('sbsp'), str(bsp_path.relative_to(root).with_suffix(''))))
    tag.recompute_checksum()
    path.parent.mkdir(parents=True, exist_ok=True)
    tag.write_atomic(path)


def resolve_wrapper(path, tags_root):
    import blam_tags
    path = _path(tags_root, path, '.prefab')
    tag = blam_tags.TagFile.read(path)
    if tag.group_tag != 'prfb' or tag.root().field('bsp reference') is None:
        raise ValueError(f'Invalid prefab: {path}')
    reference = tag.root().field('bsp reference').value
    if not reference or reference[0] != blam_tags.parse_group_tag('sbsp') or not reference[1]:
        raise ValueError(f'Missing BSP in {path}')
    bsp_path = _path(tags_root, reference[1] + BSP, BSP)
    if not bsp_path.is_file():
        raise FileNotFoundError(bsp_path)
    return bsp_path


@dataclass(frozen=True)
class Placement:
    identity: str
    name: str
    reference: str
    position: tuple
    forward: tuple
    left: tuple
    up: tuple
    scale: float

    @property
    def prefix(self):
        return 'pf_' + hashlib.sha256(self.identity.encode()).hexdigest()[:12]



def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _state_path(path, tags_root, data_root):
    relative = path.relative_to(tags_root)
    root = Path(data_root or tags_root.parent / 'data').resolve()
    return _path(root, relative.parent / '.foundry' / (path.stem + '.prefabs'), '.prefabs')


def _read_state(state, game, content):
    # Keep the rollback bytes and the baseline from the same filesystem read.
    try:
        split = content.index(b'\n')
        header = json.loads(content[:split])
        baseline = zlib.decompress(memoryview(content)[split + 1:])
    except (ValueError, zlib.error) as exc:
        raise ValueError(f'Damaged prefab backup: {state}') from exc
    if not isinstance(header, dict) or header.get('version') != 1 or header.get('game') != game:
        raise ValueError(f'Incompatible prefab backup: {state}')
    if _digest(baseline) != header.get('original'):
        raise ValueError(f'Damaged prefab backup: {state}')
    return header, baseline


def import_snapshot(path, tags_root, game, data_root):
    """Return the matching pre-placement geometry and editable marker records."""
    root = Path(tags_root).resolve()
    path = (root / path).resolve()
    if game not in PREFAB_GAMES or not path.is_relative_to(root):
        return None, ()
    state = _state_path(path, root, data_root)
    if not state.is_file():
        return None, ()
    header, original = _read_state(state, game, state.read_bytes())
    if _digest(path.read_bytes()) != header['published']:
        raise ValueError(f'{path} has changed since prefab export')
    markers = [Placement(**row) for row in header['placements']]
    for marker in markers:
        resolve_wrapper(marker.reference, root)
    return original, markers


def _load(data, game):
    import blam_tags
    if game == 'halo2':
        # Classic tags require an external schema and a filesystem path.
        with TemporaryDirectory(prefix='foundry-bsp-') as tmp:
            path = Path(tmp, 'structure' + BSP)
            path.write_bytes(data)
            tag = blam_tags.TagFile.read_classic(path, DEFINITIONS / 'halo2_mcc/scenario_structure_bsp.json')
    else:
        tag = blam_tags.TagFile.read_from_bytes(data)
    if tag.group_tag != 'sbsp':
        raise ValueError('Expected a scenario structure BSP')
    return tag


def _names(tag):
    return [row.field('name').value or ''
            for row in tag.root().field('instanced geometry instances').as_block()]


def _generated(names):
    import re
    return any(re.match(r'pf_[0-9a-f]{12}_', name) for name in names)


def _replace(path, data):
    if data is None:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    stream = NamedTemporaryFile(dir=path.parent, delete=False)
    tmp = Path(stream.name)
    try:
        with stream:
            stream.write(data)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def _publish(changes):
    """Prepare and validate the entire batch before replacing any original."""
    committed = []
    try:
        for path, previous, updated in changes:
            if previous == updated:
                continue
            if (path.read_bytes() if path.exists() else None) != previous:
                raise ValueError(f'{path} changed during prefab export')
            _replace(path, updated)
            committed.append((path, previous))
    except BaseException:
        for path, previous in reversed(committed):
            _replace(path, previous)
        raise


def prepare_reimport(path, current, scenario, tags_root, data_root, game):
    """Give incremental Tool imports the pristine BSP after scenario rollback has been armed."""
    if current is None:
        return
    state = _state_path(path, tags_root, data_root)
    if not state.is_file():
        return
    header, baseline = _read_state(state, game, state.read_bytes())
    owner = str(scenario.relative_to(tags_root)).casefold()
    if header['owner'] == owner and header['published'] == _digest(current):
        _publish([(path, current, baseline)])


def _stage(path, state, owner, game, tags_root, placements, donors, rebuilt):
    from .prefab_transfer import PrefabTransfer
    from .prefab_spatial import update_spatial

    current = path.read_bytes()
    old_state = state.read_bytes() if state.exists() else None
    base = current
    if old_state is not None:
        header, saved = _read_state(state, game, old_state)
        if header['owner'] != owner:
            if not placements and not rebuilt:
                return [], 0
            raise ValueError(f'{path} already contains prefabs owned by {header["owner"]}')
        if _digest(current) == header['published']:
            base = saved
        elif not rebuilt and current != saved:
            raise ValueError(f'{path} changed since prefab export. Back up external edits before rebuilding structure.')

    target = _load(base, game)
    names = _names(target)
    if _generated(names):
        raise ValueError(f'{path} contains prefabs without a matching backup. Re-export structure first.')
    if not placements:
        return [(path, current, base), (state, old_state, None)], 0

    transfer = PrefabTransfer(target, game)
    prefixes = set()
    indices = {}
    placements = sorted(placements, key=lambda p: p.prefix)
    for marker in placements:
        if marker.prefix in prefixes:
            raise ValueError(f'Duplicate prefab placement identity on {marker.name}')
        prefixes.add(marker.prefix)
        source = resolve_wrapper(marker.reference, tags_root)
        if source == path:
            raise ValueError(f'{marker.name} references its own BSP')
        if source not in donors:
            donor = _load(source.read_bytes(), game)
            if _generated(_names(donor)):
                raise ValueError(f'Nested prefab placements are unsupported: {source}')
            donors[source] = donor
        added = transfer.place(donors[source], source, marker.prefix, marker.position,
                               marker.forward, marker.left, marker.up, marker.scale)
        if not added:
            raise ValueError(f'No instances in {marker.reference}')
        indices[marker.prefix] = list(added)
    update_spatial(target, game, len(names))
    target.recompute_checksum()
    output = target.write_to_bytes()
    result = _names(_load(output, game))
    if (result[:len(names)] != names or len(result) != len(names) + sum(map(len, indices.values()))
            or any(not result[i].startswith(prefix + '_') for prefix, rows in indices.items() for i in rows)):
        raise ValueError(f'Prefab names failed to round-trip in {path}')
    header = dict(version=1, game=game, owner=owner, original=_digest(base), published=_digest(output),
                  placements=[asdict(p) for p in placements])
    backup = json.dumps(header, separators=(',', ':')).encode() + b'\n' + zlib.compress(base, 1)
    return [(state, old_state, backup), (path, current, output)], len(result) - len(names)


def sync_prefabs(scenario_path, tags_root, game, placements, *, regions=None, data_root=None, rebuilt=(),
                 changed_bsps=None, warn=warnings.warn):
    """Replace Foundry-owned placements in the specified scenario BSPs.

    Only BSPs just imported by Tool may establish a fresh baseline over a
    previously published tag. A tags-only update must match its backup.
    If supplied, changed_bsps collects the paths actually written.
    """
    if game not in PREFAB_GAMES:
        raise ValueError(f'Unsupported prefab game: {game}')
    tags_root = Path(tags_root).resolve()
    scenario_path = _path(tags_root, scenario_path, '.scenario')
    owner = str(scenario_path.relative_to(tags_root)).casefold()
    wanted = {name.casefold(): rows for name, rows in placements.items() if rows}
    selected = None if regions is None else {name.casefold() for name in regions}
    rebuilt = {name.casefold() for name in rebuilt}
    with TagDocument(scenario_path, tags_root=tags_root, game=game, must_exist=True) as scenario:
        paths = []
        for row in scenario.block(scenario.tag.root(), 'structure bsps'):
            ref = scenario.reference(row, 'structure bsp')
            if ref:
                path = _path(tags_root, ref.RelativePathWithExtension, BSP)
                if path not in paths:
                    paths.append(path)

    jobs = {}
    for path in paths:
        key = path.stem.casefold()
        short = key.removeprefix(scenario_path.stem.casefold() + '_')
        if key not in wanted and (selected is None or key not in selected):
            key = short
        if selected is None or key in selected:
            state = _state_path(path, tags_root, data_root)
            if key in wanted or state.exists():
                if key in jobs:
                    raise ValueError(f'Ambiguous BSP for prefab region {key}')
                jobs[key] = path, state
    missing = set(wanted).difference(jobs)
    if selected is not None:
        missing.intersection_update(selected)
    if missing:
        warn(f"No scenario BSP for prefab region(s): {', '.join(sorted(missing))}. Skipping these prefabs.")

    donors, changes, counts = {}, [], {}
    for key, (path, state) in jobs.items():
        staged, count = _stage(path, state, owner, game, tags_root, wanted.get(key, ()), donors, key in rebuilt)
        if staged:
            changes.extend(change for change in staged if change[1] != change[2])
            counts[key] = count
    _publish(changes)
    if changed_bsps is not None:
        changed_bsps.extend(path for path, _, _ in changes if path.suffix.casefold() == BSP)
    return counts
