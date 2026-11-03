"""Explicit, build-checked Reach loop_it patches and telnet capability inspection.

This module is independent of Blender and can also be run as a command-line tool.
It never changes an input executable. File offsets are compatible with Foundry's
existing suspended-process patch records: (offset, replacement, original).

The supplied 2023 builds have telnet compiled out; they cannot receive a telnet
enable patch. See blender/REACH_RUNTIME_PATCHES.md for the binary evidence and
the limits of the CPU-emulated loop_it validation.
"""

import argparse
from dataclasses import dataclass
import hashlib
from pathlib import Path
import struct
import sys


class UnsupportedReachBuild(ValueError):
    """The executable does not match one of the inspected builds."""


@dataclass(frozen=True)
class ReachBuild:
    name: str
    sha256: str
    identity: tuple[int, int, int]
    telnet_compiled_in: bool
    loop_it_records: tuple[tuple[int, bytes, bytes], ...] = ()


def _branch(offset, original):
    context = bytes.fromhex(original)
    return offset, b'\xEB' + context[1:], context


REACH_BUILDS = (
    ReachBuild(
        'reach_tag_test (2023 QFE1)',
        'cbdd8448a87a433b0dffc0de47d06db7a18b4bf868b96b057135daa86790aba8',
        (0x8664, 0x64B47B50, 0x6247000), False,
        (
            # The compiler's datum is an int32, including valid negative values.
            # Skip ONLY the two pointer-size narrowing assertions in the loop
            # evaluator. The NONE check, thread allocation, execution and cleanup
            # are preserved, as are all assertions elsewhere in the executable.
            _branch(0x69C634, '74 15 48 81 ff ff ff ff 7f 76 0c 48 8d 0d 12 1a ed 00 e8 d5 15 9c ff'),
            _branch(0x69C650, '74 0c 48 8d 0d 37 75 ee 00 e8 c2 15 9c ff'),
        ),
    ),
    ReachBuild(
        'sapien / reach_sapien (2023 QFE1)',
        'c3c9521c7f5ee6669807072e97f5298a26b84de84153c11605baff9958fc1718',
        (0x8664, 0x64B47AC8, 0x66A2000), False,
        (
            _branch(0x7A5D44, '74 15 48 81 ff ff ff ff 7f 76 0c 48 8d 0d da 47 03 01 e8 15 b2 a2 ff'),
            _branch(0x7A5D60, '74 0c 48 8d 0d af 47 03 01 e8 02 b2 a2 ff'),
        ),
    ),
    ReachBuild(
        'reach_tag_play (2023 QFE1)',
        '450dffe824dde4c9866e4448491b8b41d82995dc93159260a4def07d059e732e',
        (0x8664, 0x64B47B81, 0x5634000), False,
        (
            _branch(0x3C8AD4, '74 0c 48 8d 0d 7b 8f be 00 e8 4e 59 c6 ff'),
        ),
    ),
    ReachBuild(
        'sapien_play (2023 QFE1)',
        '1fda21569b38c189ec88124c1a682dcced8fbee11acfd4d2605f46663b26175b',
        (0x8664, 0x64B47A3E, 0x597F000), False,
        (
            _branch(0x556FBB, '74 0c 48 8d 0d 34 ea bf 00 e8 b7 33 c2 ff'),
        ),
    ),
    ReachBuild(
        'reach_tag_test_telnet (supplied modified 2024 Main build)',
        '864d71309736b9e60c065178dcf3f65a3911e313b3990778ae2a89cddbb3b57d',
        (0x8664, 0x675B4A9D, 0x5BDE000), True,
    ),
    ReachBuild(
        'sapien_play (supplied 2024 Main build)',
        '85a4c9eafdfe929c3ac64e8df2decdfef78bfae39807d2f723507060cffbb4cb',
        (0x8664, 0x675B4A55, 0x5431000), True,
    ),
    ReachBuild(
        'reach_tag_play (supplied 2024 Main build)',
        '571afb472d766168201f8fdff24b4cc289dfc4de892fd3e8a16fc48c5e1b3467',
        (0x8664, 0x675B4B02, 0x50E7000), True,
    ),
)


def _identity(data):
    try:
        if data[:2] != b'MZ':
            raise ValueError
        pe = struct.unpack_from('<I', data, 0x3C)[0]
        if data[pe:pe + 4] != b'PE\0\0':
            raise ValueError
        if struct.unpack_from('<H', data, pe + 24)[0] != 0x20B:
            raise ValueError
        return (struct.unpack_from('<H', data, pe + 4)[0],
                struct.unpack_from('<I', data, pe + 8)[0],
                struct.unpack_from('<I', data, pe + 80)[0])
    except (ValueError, struct.error) as exc:
        raise UnsupportedReachBuild('Not a supported 64-bit Reach PE executable') from exc


def identify_build(data):
    """Verify the entire file, accepting only explicitly inspected edits.

    Checking a filename or timestamp alone is insufficient. Normalize only the
    explicitly allowed edits before checking the original whole-file SHA-256.
    A mismatched instruction, other modification or truncated file is refused.
    """
    identity = _identity(data)
    for build in REACH_BUILDS:
        if build.identity != identity:
            continue
        normalized = bytearray(data)
        if build.sha256 == 'c3c9521c7f5ee6669807072e97f5298a26b84de84153c11605baff9958fc1718':
            # The original reference Sapien was already snapshot-patched. The
            # Steam original differs ONLY at these two instructions (SHA-256
            # 599217050f67a465fa3f21720bb7b1207710c899b403f46f7b0b544f251da79e).
            # Normalize either inspected form, then still verify the FULL file.
            for offset in (0xBC786D, 0xBC8197):
                if data[offset:offset + 3] in (b'\x45\x33\xc0', b'\x45\x8b\xc0'):
                    normalized[offset:offset + 3] = b'\x45\x8b\xc0'
        for offset, replacement, original in build.loop_it_records:
            current = data[offset:offset + len(original)]
            if current not in (original, replacement):
                raise UnsupportedReachBuild(
                    f'{build.name}: unexpected instructions at file offset 0x{offset:X}')
            normalized[offset:offset + len(original)] = original
        if hashlib.sha256(normalized).hexdigest() == build.sha256:
            return build
        raise UnsupportedReachBuild(
            f'{build.name}: whole-file SHA-256 differs from the inspected executable')
    raise UnsupportedReachBuild('Unknown Reach executable build; no patches were applied')


def patch_records(data, *, loop_it=True, telnet=False):
    """Return validated records suitable for a suspended-process memory patch.

    Requesting telnet on a build whose implementation was removed fails before
    returning any patches. A compiled-in listener is a capability observation,
    not a guarantee that a socket is currently listening or reachable.
    """
    if not loop_it and not telnet:
        return []
    build = identify_build(data)
    if telnet and not build.telnet_compiled_in:
        raise UnsupportedReachBuild(
            f'{build.name}: telnet is compiled out. Restoring the listener and '
            'its hooks requires a separate code backport; no enable-byte patch exists.')
    if not loop_it:
        return []
    return [record for record in build.loop_it_records
            if data[record[0]:record[0] + len(record[1])] != record[1]]


def patch_copy(source, destination, *, telnet=False):
    """Create a separate patched copy; refuse to overwrite any existing file."""
    source, destination = Path(source), Path(destination)
    if source.resolve() == destination.resolve():
        raise ValueError('The output must be a separate file; in-place patching is disabled')
    data = source.read_bytes()
    build = identify_build(data)
    records = patch_records(data, telnet=telnet)
    if not records:
        raise ValueError(f'{build.name}: no loop_it changes are needed; no copy was written')
    result = bytearray(data)
    for offset, replacement, _ in records:
        result[offset:offset + len(replacement)] = replacement
    # Verify the completed image before creating the output.
    identify_build(result)
    with destination.open('xb') as output:
        output.write(result)
    return build, records


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('executables', nargs='+', type=Path)
    parser.add_argument('--output', type=Path,
                        help='Create a loop_it-patched copy of one input (never overwrite)')
    parser.add_argument('--require-telnet', action='store_true',
                        help='Refuse executables without a compiled-in telnet implementation')
    args = parser.parse_args(argv)
    if args.output and len(args.executables) != 1:
        parser.error('--output requires exactly one input executable')
    failed = False
    for path in args.executables:
        try:
            data = path.read_bytes()
            build = identify_build(data)
            records = patch_records(data, telnet=args.require_telnet)
            print(f'{path}: {build.name}')
            print('  Telnet: ' + ('implementation present (TCP 23)' if build.telnet_compiled_in
                                   else 'compiled out; no enable-byte patch'))
            print('  loop_it: ' + (f'{len(records)} byte change(s) available' if records else
                                    'the identified assertion bug is absent or already patched'))
            for offset, replacement, original in records:
                print(f'    file 0x{offset:X}: {original[0]:02X} -> {replacement[0]:02X}')
            if args.output:
                patch_copy(path, args.output, telnet=args.require_telnet)
                print(f'  Wrote {args.output}')
        except (OSError, ValueError) as exc:
            print(f'{path}: {exc}', file=sys.stderr)
            failed = True
    return 1 if failed else 0


if __name__ == '__main__':
    raise SystemExit(main())
