"""Reach's two native syntax writers, with a per-request private output path."""
import struct

from .reach_remote_patch import _Code


MESSAGE = 0x84B2
WRITERS = (0x150dd0, 0x151030)
LOOKUP_CALLS = (0x150e13, 0x151073)
PREFERENCE_LOOKUP = 0x10ee40
CAPACITY = 261
PATH = 24


def lookup(base, address, request):
    """Replace only the path lookup inside each writer while our request runs."""
    code = _Code(address)
    code.emit(b'\x31\xc0')
    code.rip(b'\x87\x05', request + 16)
    code.emit(b'\x85\xc0')
    code.jump(b'\x0f\x84', 'ordinary')
    code.rip(b'\x8b\x05', request + 20)
    code.emit(bytes.fromhex('83 f8 02'))  # Length includes the NUL.
    code.jump(b'\x0f\x82', 'reject')
    code.emit(b'\x3d' + struct.pack('<I', CAPACITY))
    code.jump(b'\x0f\x87', 'reject')
    code.emit(bytes.fromhex('41 3b 00'))  # Native caller's destination capacity.
    code.jump(b'\x0f\x87', 'reject')
    code.rip(b'\x4c\x8d\x1d', request + PATH)
    code.emit(bytes.fromhex('45 31 d2'))
    code.label('copy')
    code.emit(bytes.fromhex('43 8a 0c 13 42 88 0c 12 41 ff c2 41 39 c2'))
    code.jump(b'\x0f\x82', 'copy')
    code.emit(bytes.fromhex('41 89 00 b8 01 00 00 00 c3'))
    code.label('reject')
    code.emit(bytes.fromhex('31 c0 c3'))
    code.label('ordinary')
    code.rip(b'\xe9', base + PREFERENCE_LOOKUP)
    return code.finish()


def dispatch(base, address, request):
    """Consume one request on the editor thread after checking the loaded tag."""
    code = _Code(address)
    code.emit(bytes.fromhex('48 83 ec 28 31 c0'))
    code.rip(b'\x87\x05', request)
    code.emit(bytes.fromhex('83 e8 01 83 f8 01'))
    code.jump(b'\x0f\x87', 'unused')
    code.emit(bytes.fromhex('89 44 24 20'))
    code.call(base + 0x42dd80)
    code.rip(b'\x48\x3b\x05', request + 8)
    code.jump(b'\x0f\x85', 'stale')
    code.rip(b'\xc7\x05', request + 16, b'\x01\0\0\0')
    code.emit(bytes.fromhex('83 7c 24 20 00'))
    code.jump(b'\x0f\x85', 'ultraedit')
    code.call(base + WRITERS[0])
    code.jump(b'\xe9', 'completed')
    code.label('ultraedit')
    code.call(base + WRITERS[1])
    code.label('completed')
    code.rip(b'\xc7\x05', request + 16, bytes(4))
    code.emit(bytes.fromhex('b8 01 00 00 00'))
    code.jump(b'\xe9', 'publish')
    code.label('stale')
    code.emit(bytes.fromhex('b8 02 00 00 00'))
    code.label('publish')
    code.rip(b'\x89\x05', request + 4)
    code.jump(b'\xe9', 'return')
    code.label('unused')
    code.emit(bytes.fromhex('31 c0'))
    code.label('return')
    code.emit(bytes.fromhex('48 83 c4 28 c3'))
    return code.finish()


def window_callback(address, command, previous, request):
    """Leave every existing Sapien window message and script command intact."""
    code = _Code(address)
    code.emit(b'\x81\xfa' + struct.pack('<I', MESSAGE))
    code.jump(b'\x0f\x85', 'previous')
    code.rip(b'\x83\x3d', request, b'\0')
    code.jump(b'\x0f\x84', 'previous')
    code.rip(b'\xe9', command)
    code.label('previous')
    code.rip(b'\xe9', previous)
    return code.finish()


def install(process, code_address, request, previous, records):
    base = process.base
    lookup_address, command_address = code_address + 0x80, code_address + 0x180
    callbacks = (window_callback(code_address, command_address, previous, request),
                 lookup(base, lookup_address, request), dispatch(base, command_address, request))
    for pointer, data, capacity in zip((code_address, lookup_address, command_address), callbacks, (0x80, 0x100, 0x180)):
        if len(data) > capacity:
            raise ValueError('Script-name export exceeds its native allocation')
        process.write(pointer, data)
    unwind = request + 0x300
    process.write(unwind, bytes.fromhex('01 04 01 00 04 42 00 00'))
    records.append((command_address - base, command_address + len(callbacks[-1]) - base, unwind - base))
    process.protect(code_address, 0x1000, 0x20)
    process.check(process.k.FlushInstructionCache(process.h, code_address, 0x1000))
    for site in LOOKUP_CALLS:
        expected = b'\xe8' + struct.pack('<i', PREFERENCE_LOOKUP - site - 5)
        redirect = b'\xe8' + struct.pack('<i', lookup_address - base - site - 5)
        process.patch(base + site, expected, redirect)
    process.sapien_name_export_window = code_address
    process.sapien_name_export_request = request
