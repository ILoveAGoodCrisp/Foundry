"""The JMS render skeleton required by Halo 2/3/ODST animation compilers."""
from pathlib import Path
import math

from ..exceptions import ExportCancelled
from .jms_format import Reader, Node, JMS, JMSError
from .writers import VERSIONS


def _nodes(path, *, game='halo2', animation=False):
    """Read only the hierarchy, without loading mesh or animation payloads."""
    try:
        with path.open(encoding='utf-8-sig') as stream:
            reader = Reader(stream)
            version = reader.integer()
            if animation:
                if version not in {16394, 16395}:
                    raise JMSError(f'Unsupported animation version {version}')
                reader.integer()  # checksum
                reader.integer()  # frames
                reader.number()   # frame rate
                for _ in reader.count():
                    reader.text()  # actors
                return [Node(reader.text(), reader.integer(), None) for _ in reader.count()]
            if not 8205 <= version <= VERSIONS[game][0]:
                raise JMSError(f'Unsupported {game} JMS version {version}')
            return [Node(reader.text(), reader.integer(), reader.transform()) for _ in reader.count()]
    except (OSError, ValueError) as error:
        raise ExportCancelled(f'Cannot read animation skeleton from {path}: {error}') from error


def _hierarchy(nodes):
    if not nodes or len({n.name for n in nodes}) != len(nodes):
        raise ExportCancelled('Animation skeleton must have unique, nonempty nodes')
    if any(n.parent < -1 or n.parent >= len(nodes) or n.parent == i for i, n in enumerate(nodes)):
        raise ExportCancelled('Animation skeleton has an invalid parent index')
    return {n.name: nodes[n.parent].name if n.parent != -1 else None for n in nodes}


def _validate(actual, expected, path, *, transforms):
    if _hierarchy(actual) != _hierarchy(expected):
        raise ExportCancelled(f'{path}: render skeleton does not match the animation. Export the matching model first')
    if not transforms:
        return
    by_name = {n.name: n for n in actual}
    for node in expected:
        a, b = by_name[node.name].transform, node.transform
        position_matches = all(math.isclose(x, y, rel_tol=1e-6, abs_tol=1e-4)
                               for x, y in zip(a.translation, b.translation))
        rotations = (a.rotation, b.rotation)
        lengths = [math.sqrt(sum(v * v for v in q)) for q in rotations]
        rotation_matches = all(math.isfinite(v) and v > 0 for v in lengths)
        if rotation_matches:
            dot = sum(x * y for x, y in zip(*rotations)) / math.prod(lengths)
            rotation_matches = math.isfinite(dot) and abs(dot) >= 1 - 1e-8
        if not position_matches or not rotation_matches:
            raise ExportCancelled(f'{path}: rest transform for {node.name} differs from the animation rig. Export the matching model first')


def render_sources(asset_path):
    # Even H3/ODST model-animations ignores ASS files. Leave model geometry
    # untouched and supply a separate JMS skeleton when ASS is the only input.
    directory = Path(asset_path, 'render')
    return sorted(p for p in directory.iterdir() if p.is_file() and p.suffix.lower() == '.jms') if directory.is_dir() else []


def skeleton_output(asset_path, skeleton, *, game='halo2'):
    """Reuse compatible render files verbatim, or prepare a skeleton-only JMS."""
    _hierarchy(skeleton.nodes)
    sources = render_sources(asset_path)
    for source in sources:
        _validate(_nodes(source, game=game), skeleton.nodes, source, transforms=True)
    if sources:
        return None
    return (Path(asset_path, 'render', 'foundry_animation_skeleton.jms'),
            JMS(name='foundry_animation_skeleton', version=VERSIONS[game][0],
                nodes=skeleton.nodes, checksum=skeleton.checksum))


def validate_existing_sources(asset_path, *, game='halo2'):
    """Tags Only must use compatible disk inputs before touching graph templates."""
    sources = render_sources(asset_path)
    if not sources:
        raise ExportCancelled('Animation compilation needs a render JMS skeleton source. Run a Full export first')
    directory = Path(asset_path, 'animations')
    animations = sorted(p for p in directory.iterdir() if p.is_file() and p.suffix.lower().startswith('.jm')) if directory.is_dir() else []
    if not animations:
        raise ExportCancelled('No animation intermediates were found. Run a Full export first')
    skeletons = [(p, _nodes(p, game=game)) for p in sources]
    for animation in animations:
        expected = _nodes(animation, game=game, animation=True)
        for source, nodes in skeletons:
            _validate(nodes, expected, source, transforms=False)
