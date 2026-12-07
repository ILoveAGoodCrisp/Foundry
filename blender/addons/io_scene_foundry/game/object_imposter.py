"""Object imposter inputs, native capture completion, and source-file staging.

No Blender API calls: all project paths and tag reads have explicit ownership.
"""
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
import re
import shutil
from tempfile import TemporaryDirectory
import time

from . import object_snapshot_patch, reach_model
from .object_imposter_native import H4_TAG_TEST

SCENARIO = 'levels/temp/imposter/imposter.scenario'
SUPPORTED_GAMES = frozenset({'reach', 'halo4', 'halo2a'})
REACH_QUALITIES = ('default', 'high', 'super')
CAPTURES = {
    # (pending object snapshot, screenshot busy byte, mask)
    'cbdd8448a87a433b0dffc0de47d06db7a18b4bf868b96b057135daa86790aba8': (0x45A0279, 0x45A0014, 0xff),
    H4_TAG_TEST: (0x5323A09, 0x53237A4, 1),
}


@dataclass(frozen=True)
class ObjectSource:
    game: str
    tags: Path
    object_tag: str
    model_tag: str

    @property
    def output(self):
        return self.tags / Path(self.model_tag).with_suffix('.imposter_model')


def source_for(tags, path, game):
    from ..tags.backend import read_only_tags
    from ..tags.object import ObjectDocument
    from ..tags.model import ModelDocument
    if game not in SUPPORTED_GAMES:
        raise ValueError('Object imposters require Reach, Halo 4 or H2AMP')
    tags = Path(tags).resolve()
    relative = reach_model.object_tag(tags, path, game)
    with read_only_tags(), ObjectDocument(relative, tags_root=tags, game=game, must_exist=True) as obj:
        ref = obj.reference_model.Path
        if ref is None or not Path(ref.Filename).is_file():
            raise ValueError('The selected object needs an exported model tag')
        model_path = Path(ref.Filename).resolve()
        if not model_path.is_relative_to(tags):
            raise ValueError('The object model must be inside this project tags folder')
        model = model_path.relative_to(tags).as_posix()
        reach_model.quote(model)
        if len(model) >= 256:
            raise ValueError('The snapshot model path must be shorter than 256 characters')
        with ModelDocument(model, tags_root=tags, game=game, must_exist=True) as doc:
            render = doc.reference(doc.tag.root(), 'render model')
            if render is None or not Path(render.Filename).is_file():
                raise ValueError('The selected model needs an exported render model')
    return ObjectSource(game, tags, relative, model)


def install_scenario(tags, game, resources=None):
    """Copy missing template tags; keep any existing project copies intact."""
    resources = Path(resources or Path(__file__).resolve().parents[1] / 'resources/imposter')
    source = resources / ('reach' if game == 'reach' else 'corinth')
    files = sorted(p for p in source.iterdir() if p.is_file()) if source.is_dir() else []
    if not {'imposter.scenario', 'imposter.scenario_structure_bsp'} <= {p.name for p in files}:
        raise FileNotFoundError('Foundry is missing its imposter scenario resources')
    tags = Path(tags).resolve()
    destination = tags / Path(SCENARIO).parent
    if not destination.resolve().is_relative_to(tags):
        raise ValueError('The imposter scenario folder must remain inside this project')
    destination.mkdir(parents=True, exist_ok=True)
    for path in files:
        target = destination / path.name
        if not target.exists():
            # Exclusive creation prevents a second launch replacing a tag.
            with target.open('xb') as output:
                output.write(path.read_bytes())
    return tags / SCENARIO


def task_sources(project, task, *, include_reports=True):
    """The patched exporter writes .oss/.osk below reports; TIFFs stay in cache."""
    project = Path(project)
    stem = f'task{task:04d}'
    roots = [project / 'imposter_cache/objects']
    reports = project / 'reports'
    if include_reports and reports.is_dir():
        roots.extend(reports.glob('**/imposter_cache/objects'))
    found = {}
    for root in roots:
        for path in root.glob(stem + '*'):
            if not path.is_file() or not (path.name in {stem + '.oss', stem + '.osk'}
                    or re.fullmatch(re.escape(stem) + r'_\d+_\d+\.tiff?', path.name, re.I)):
                continue
            stat = path.stat()
            found[path] = (stat.st_size, stat.st_mtime_ns)
    return found


def clear_capture_cache(project):
    """Reuse the native objects cache, including the split Reach/H4 reports."""
    project = Path(project).resolve()
    cache = project / 'imposter_cache'
    roots = [cache / 'objects']
    reports = project / 'reports'
    if reports.exists():
        roots.extend(reports.glob('**/imposter_cache/objects'))
    # Validate all targets before any removal. Never follow redirected cache
    # folders or their children outside the project (including Windows junctions).
    for root in (cache, *roots):
        if root.resolve() != root or root.is_symlink():
            raise ValueError('The object imposter cache must stay inside this project')
    for root in roots:
        if root.exists() and (not root.is_dir() or any(
                child.resolve() != child or child.is_symlink() for child in root.rglob('*'))):
            raise ValueError('The object imposter cache contains a redirected path')
    for root in roots:
        if root.exists():
            shutil.rmtree(root)
    (cache / 'objects').mkdir(parents=True, exist_ok=True)
    return cache / 'objects'


def stage_sources(files, destination, model_tag, task):
    """Require a complete matching source set, never process an old capture."""
    stem = f'task{task:04d}'
    by_name = {}
    for path in sorted(map(Path, files)):
        if path.name in by_name:
            raise RuntimeError(f'Ambiguous snapshot file: {path.name}')
        by_name[path.name] = path
    for name in (stem + '.oss', stem + '.osk'):
        if name not in by_name or not by_name[name].stat().st_size:
            raise RuntimeError(f'Snapshot did not produce {name}; see the TagTest/Tool log')
    text = by_name[stem + '.oss'].read_text(encoding='ascii')
    match = re.search(r'^model_filename\s+(.+?)\s*$', text, re.M)
    normalize = lambda p: str(Path(p.replace('\\', '/')).with_suffix('')).replace('\\', '/').casefold()
    if not match or normalize(match[1]) != normalize(model_tag):
        raise RuntimeError('The captured model does not match the selected object')
    if not re.search(r'^snapshot_type\s+object\s*$', text, re.M):
        raise RuntimeError('The source files are not an object snapshot')
    permutations = [int(n) for n in re.findall(r'^permutation_count\s+(\d+)', text, re.M)]
    regions = re.search(r'^region_count\s+(\d+)', text, re.M)
    if not regions or int(regions[1]) != len(permutations):
        raise RuntimeError('The snapshot is incomplete: missing model regions')
    if not permutations or not any(permutations):
        raise RuntimeError('The snapshot contains no model permutations')
    for region, count in enumerate(permutations):
        for permutation in range(count):
            name = f'{stem}_{region:02d}_{permutation:02d}.tif'
            if name not in by_name or not by_name[name].stat().st_size:
                raise RuntimeError(f'The snapshot is incomplete: missing {name}')
    destination = Path(destination)
    destination.mkdir(parents=True, exist_ok=True)
    for name, source in by_name.items():
        target = destination / name
        if source.resolve() == target.resolve():
            continue  # Native TIFFs (and all H2AMP sources) already live here.
        with target.open('xb') as output, source.open('rb') as input:
            shutil.copyfileobj(input, output)
    return destination / stem


def capture_profile(image):
    profile = CAPTURES.get(image.build.sha256)
    if profile is None or image.profile.tool != 'tag_test':
        raise ValueError('Object generation requires a verified standard Reach/H4 TagTest')
    if not object_snapshot_patch.patch_records('', image.profile.game, 'tag_test', data=image.data):
        raise ValueError('No verified object_snapshot file fix for this TagTest')
    return profile


def validate_processed(path):
    """Tool exits successfully even when a blank capture yields empty meshes."""
    path = Path(path)
    if not path.is_file():
        raise RuntimeError(f'Tool did not create {path.name}; see the process-imposter log')
    nonempty = False
    with path.open(encoding='ascii') as metadata:
        for line in metadata:
            words = line.split()
            if words[:1] != ['mesh']:
                continue
            try:
                vertices, indices = map(int, words[1:])
            except ValueError:
                raise RuntimeError('Tool produced invalid imposter mesh metadata') from None
            # The coarsest native tier can retain unused vertices with no
            # triangles, even when the other tiers contain valid geometry.
            if vertices < 0 or indices < 0 or (indices and not vertices):
                raise RuntimeError('Tool produced invalid imposter mesh counts')
            nonempty |= vertices > 0 and indices > 0
    if not nonempty:
        raise RuntimeError('The object snapshot produced no geometry. The capture images may be blank; '
                           'see imposter_cache/objects. The imposter tag was not rebuilt')


@contextmanager
def build_quality(source, quality):
    """Set the source model's build option and restore the prior tags on failure."""
    if quality is None:
        yield
        return

    from ..tags.model import ModelDocument
    output = source.output
    if output.resolve() != output:
        raise ValueError('The object imposter tag must be inside the source model folder')
    options = dict(tags_root=source.tags, game=source.game, must_exist=True)
    with TemporaryDirectory(prefix='foundry_imposter_', dir=output.parent) as temporary:
        backup = Path(temporary) / output.name
        if output.is_file():
            shutil.copy2(output, backup)
        with ModelDocument(source.model_tag, **options) as model:
            root = model.tag.root()
            field = model.required_field(root, 'imposter quality')
            previous_quality = field.value
            previous_reference = model.value(root, 'imposter model')
            if previous_quality != quality:
                field.set(quality)
                model.tag_has_changes = True
        try:
            yield
        except BaseException:
            try:
                if backup.is_file():
                    # A failed Tool launch can leave the destination untouched or read-only.
                    if not output.is_file() or backup.read_bytes() != output.read_bytes():
                        backup.replace(output)
                else:
                    output.unlink(missing_ok=True)
            finally:
                with ModelDocument(source.model_tag, **options) as model:
                    root = model.tag.root()
                    field = model.required_field(root, 'imposter quality')
                    if field.value == quality and previous_quality != quality:
                        field.set(previous_quality)
                        model.tag_has_changes = True
                    field = model.required_field(root, 'imposter model')
                    if field.value != previous_reference:
                        ref = model.reference(root, 'imposter model')
                        if ref is not None and Path(ref.Filename) == output:
                            field.set(previous_reference)
                            model.tag_has_changes = True
            raise


def validate_output(source, *, quality=None):
    """Check the generated editable geometry before reporting/assigning success."""
    from ..tags.backend import TagDocument, read_only_tags
    with read_only_tags(), TagDocument(source.output, tags_root=source.tags,
                                      game=source.game, must_exist=True) as tag:
        root = tag.tag.root()
        if quality is not None and tag.value(root, 'quality') != REACH_QUALITIES.index(quality):
            raise RuntimeError(f'Tool did not build {source.output.name} at {quality} quality')
        geometry = root.field('geometry').as_struct()
        counts = [(len(tag.block(mesh, 'raw vertices')), len(tag.block(mesh, 'raw indices')))
                  for mesh in tag.block(geometry, 'per mesh temporary')]
    if not any(vertices > 0 and indices > 0 for vertices, indices in counts):
        raise RuntimeError(f'{source.output.name} contains no usable geometry; '
                           'see the imposter capture images and Tool logs')
    return sum(v for v, _ in counts), sum(i for _, i in counts)


def capture(session, source, task, cancelled, progress, *, load_timeout=300, capture_timeout=1800):
    pending, busy, mask = capture_profile(session.process.image)
    project = Path(session.project_path)
    # Reach/H4's builder appends tag extensions itself. A .model suffix in the
    # snapshot metadata becomes "asset.model.imposter_model" and fails to load
    # the source model. 2AMP's newer builder handles that suffix separately.
    snapshot_model = Path(source.model_tag).with_suffix('').as_posix()
    commands = (f'(drop {reach_model.quote(source.object_tag)})',
                f'(object_snapshot {task} {reach_model.quote(snapshot_model)})')

    def operation(client, deadline):
        process = session.process
        def check():
            if cancelled.is_set(): raise RuntimeError('Object imposter generation cancelled')
            if process.poll() is not None: raise RuntimeError('TagTest closed before capture finished')
            if time.monotonic() >= deadline: raise TimeoutError('Object snapshot timed out')
        def request(text, timeout=30):
            check()
            return client.request(text, max(.01, min(timeout, deadline - time.monotonic())))
        def active():
            check()
            return bool(process.read(process.base + pending, 1)[0]
                        or process.read(process.base + busy, 1)[0] & mask)
        for offset, new, old in object_snapshot_patch.patch_records('', source.game, 'tag_test', data=process.image.data):
            if process.read(process.base + process.image.rva(offset), len(new)) != new:
                raise RuntimeError('TagTest is missing the snapshot file-output fix')
        progress('Waiting for the imposter scenario to load')
        previous = None
        load_deadline = min(deadline, time.monotonic() + load_timeout)
        while True:
            if time.monotonic() >= load_deadline: raise TimeoutError('The imposter scenario did not load')
            tick = request('(game_tick_get)')
            if tick.type_id != 8: raise RuntimeError('Unexpected scenario readiness reply')
            if previous is not None and tick.value > previous >= 0: break
            previous = tick.value
            time.sleep(.25)
        if active(): raise RuntimeError('TagTest is already taking a snapshot')
        progress('Spawning the selected object')
        if request(commands[0]).type_id != 4: raise RuntimeError('Unexpected object spawn reply')
        before = task_sources(project, task)
        if before: raise RuntimeError('The chosen capture slot is no longer empty')
        progress('Capturing object imposters')
        if request(commands[1], capture_timeout).type_id != 4:
            raise RuntimeError('Unexpected object snapshot reply')
        if source.game == 'halo4':
            address = getattr(process, 'object_snapshot_status', None)
            if not address or int.from_bytes(process.read(address, 4), 'little') != 1:
                raise RuntimeError('H4 could not schedule the model snapshot; check the model and TagTest log')
        while active(): time.sleep(.1)
        request('(+ 0 0)')  # cross the render boundary; never replay on disconnect
        check()
        after = task_sources(project, task)
        fresh = {path for path, stat in after.items() if stat[0] and stat != before.get(path)}
        if not fresh: raise RuntimeError('TagTest produced no object snapshot files')
        return fresh
    return session._submit_operation(operation, timeout=load_timeout + capture_timeout)


class NativeConfigBackup:
    """Preserve project config files that 2AMP's generator creates/removes."""
    def __init__(self, project, backup):
        self.project, self.backup = Path(project).resolve(), Path(backup).resolve()
        self.saved = []

    def __enter__(self):
        # An existing backup can contain originals from an interrupted process;
        # never overwrite it or clear it as part of the disposable capture data.
        if not self.backup.is_relative_to(self.project):
            raise ValueError('The imposter config backup must stay inside the project')
        self.backup.mkdir(parents=True, exist_ok=False)
        try:
            targets = [self.project / f'config_{i}_{kind}.txt' for i in range(7) for kind in ('wh', 'bk')]
            for path in targets:
                if path.resolve() != path or path.is_symlink() or (path.exists() and not path.is_file()):
                    raise ValueError('The native imposter configs must be files inside the project')
                if path.exists():
                    target = self.backup / path.name
                    path.rename(target)
                    self.saved.append((path, target))
            return self
        except BaseException:
            self.__exit__(None, None, None)
            raise

    def __exit__(self, *unused):
        for path, backup in reversed(self.saved):
            if path.exists():
                path.unlink()
            backup.rename(path)
        self.saved.clear()
        self.backup.rmdir()
