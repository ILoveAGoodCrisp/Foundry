"""Automated TagTest captures. Worker code never accesses Blender.

These HS functions enqueue rendering; their void reply is NOT completion.
Read the native capture state in an exact, verified build, then require fresh
source files before allowing conversion. Never replay a capture after a drop.
"""
from dataclasses import dataclass
from pathlib import Path
import time

from .reach_remote_command import encode_expression, PROTOCOLS


@dataclass(frozen=True)
class CaptureProfile:
    game: str
    cubemap: int
    imposter: int = 0
    # RVA and bytes of the instruction which queues each capture.
    checks: tuple = ()


PROFILES = {
    '59a78f2c96034d7ceb5d710505b2b36813aa141fc81a083e3f952973dbce4602':
        CaptureProfile('halo3', 0x1873C30, checks=((0x8A72F0, '89053ac9fc00'),)),
    '354ec94158aecce3e9d0f6463023ad5fa6d2afe49b390e6067ebc17465c63c2d':
        CaptureProfile('halo3odst', 0x194FF30, checks=((0x912360, '8905cadb0301'),)),
    'cbdd8448a87a433b0dffc0de47d06db7a18b4bf868b96b057135daa86790aba8':
        CaptureProfile('reach', 0x2030970, 0x45A0284,
                       ((0x7CF5C0, '8905aa138601'), (0x50E7DA, 'c605a31a090401'))),
    'b7468db9fd160b035c329540ee0b0d47bcf609e1ba6e85ae4f204b70661113a6':
        CaptureProfile('halo4', 0x246E9A0, 0x5323A14,
                       ((0x85DE50, '89054a0bc101'), (0x655E9C, 'c60571dbcc0401'))),
    'dfb6c46be223bb13bc7daaf294c2063bf240c8200d7c4f59d6f9e7a67a204a47':
        CaptureProfile('halo2a', 0x246FE80, 0x39876E4,
                       ((0x85B8D0, '8905aa45c101'), (0x652A3C, 'c605a14c330301'))),
}


def profile_for(image, kind):
    profile = PROFILES.get(image.build.sha256)
    if profile is None or image.profile.game != profile.game or image.profile.tool != 'tag_test':
        raise ValueError('Automatic farming requires a verified TagTest capture build')
    if kind not in {'cubemap', 'imposter'} or not getattr(profile, kind):
        raise ValueError(f'{kind.title()} Farm is not supported by this game')
    return profile


def source_files(directory, kind):
    suffixes = {'.oss'} if kind == 'imposter' else {'.dds', '.tif', '.tiff', '.tga'}
    return {p: (p.stat().st_size, p.stat().st_mtime_ns)
            for p in Path(directory).rglob('*') if p.is_file() and p.suffix.lower() in suffixes}


def init_text(game, scenario):
    # No console injection through a selected filename.
    path = Path(scenario)
    scenario = str(path.with_suffix('') if path.suffix.casefold() == '.scenario' else path).replace('/', '\\')
    if any(c in scenario for c in '"\r\n\0'):
        raise ValueError('The scenario path contains unsupported characters')
    scenario.encode('ascii')
    prune = 'prune_globals' if game in {'halo4', 'halo2a'} else 'prune_global'
    load_all_tags = 'scenario_load_all_tags 1\n' if game in {'halo3', 'halo3odst'} else ''
    return f'{load_all_tags}{prune} 1\nrun_game_scripts 0\ngame_start "{scenario}"\n'


def capture(session, kind, directory, bsps, cancelled, progress, *, load_timeout=300,
            capture_timeout=7200, warning=None):
    """Queue one serialized capture plan; return its fresh source-file manifest."""
    profile = profile_for(session.process.image, kind)
    commands = ([('(cubemap_dynamic_generate)', 'Generating cubemaps')]
                if kind == 'cubemap' else
                [(f'(structure_instance_snapshot {index})', f'Generating imposters: {name}')
                 for index, name in bsps])
    if not commands:
        raise ValueError('Select at least one BSP')
    for command, _ in commands:
        encode_expression(command, PROTOCOLS[profile.game])
    load_deadline = time.monotonic() + load_timeout

    def operation(client, deadline):
        process = session.process

        def check():
            if cancelled.is_set():
                raise RuntimeError('Farm cancelled; TagTest was left open')
            if process.poll() is not None:
                raise RuntimeError('TagTest closed before the farm finished')
            if time.monotonic() >= deadline:
                raise TimeoutError('The farm timed out; TagTest was left open')

        def request(expression, limit):
            check()
            return client.request(expression, max(.01, min(limit, deadline - time.monotonic())))

        def state():
            check()
            size = 4 if kind == 'cubemap' else 1
            return int.from_bytes(process.read(process.base + getattr(profile, kind), size), 'little')

        for rva, data in profile.checks:
            expected = bytes.fromhex(data)
            if process.read(process.base + rva, len(expected)) != expected:
                raise RuntimeError('The capture code changed; automatic farming stopped')

        progress('Waiting for the scenario to load')
        previous = None
        while True:
            check()
            if time.monotonic() >= load_deadline:
                raise TimeoutError('The scenario did not start within five minutes')
            tick = request('(game_tick_get)', min(30, load_deadline - time.monotonic()))
            if tick.type_id != 8:
                raise RuntimeError('Unexpected scenario readiness reply')
            if previous is not None and tick.value > previous >= 0:
                break
            previous = tick.value
            time.sleep(.25)

        generated = set()
        for command_index, (command, label) in enumerate(commands):
            if state():
                raise RuntimeError('TagTest is already capturing; wait for it to finish')
            capture_directory = (Path(directory) / f'bsp{bsps[command_index][0]:02d}'
                                 if kind == 'imposter' else directory)
            before = source_files(capture_directory, kind)
            progress(label)
            # A reply only acknowledges scheduling the work. No retry here.
            result = request(command, capture_timeout)
            if kind == 'cubemap' and result.type_id != 4:
                raise RuntimeError('Unexpected capture reply')
            capture_deadline = min(deadline, time.monotonic() + capture_timeout)
            while state():
                if time.monotonic() >= capture_deadline:
                    raise TimeoutError(f'{label} timed out; TagTest was left open')
                time.sleep(.1)
            # A round trip after the native state clears crosses the render
            # completion boundary and detects a lost connection before conversion.
            request('(+ 0 0)', 30)
            check()
            after = source_files(capture_directory, kind)
            fresh = {p for p, stat in after.items() if stat[0] and stat != before.get(p)}
            error = ('Unexpected capture reply' if result.type_id != 4 else
                     'No new source files. Check zone sets and TagTest output' if not fresh else '')
            if error:
                if kind != 'imposter':
                    raise RuntimeError(f'{label}: {error}')
                # Native idle + the completion barrier above prove it is safe
                # to queue the next BSP. A dead process, cancellation, hung
                # render or lost connection still propagates out of the plan.
                name = bsps[command_index][1]
                if warning:
                    warning(name, 'capture failed', error)
                else:
                    progress(f'WARNING: {name} — capture failed: {error}')
                continue
            generated.update(fresh)
        return generated

    return session._submit_operation(operation, timeout=load_timeout + capture_timeout * len(commands))
