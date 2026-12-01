"""Replace only the affected lights under Reach's native lighting lock."""
from .reach_remote_patch import _Code


RECORD_OFFSET = 0x50
RECORD_SIZE = 16
UNWIND = bytes.fromhex('01 09 05 00 09 42 05 c0 03 70 02 60 01 30 00 00')


def publish(base, address, data):
    """Swap staged headers, create candidates, then retire the previous lights.

    The outer transaction has verified all sources and salted handles. Leave
    the prior headers and instances intact on allocation failure. Native
    creation resolves custom geometry by scenario index, so the source header
    must be installed while the candidates are created.
    """
    c = _Code(address)
    c.emit(bytes.fromhex('53 56 57 41 54 48 83 ec 28'))
    c.rip(b'\x48\x8d\x1d', data)
    c.emit(bytes.fromhex('48 39 d9'))
    c.jump(b'\x0f\x85', 'reject')
    c.emit(bytes.fromhex('81 7b 14 00 01 00 00')); c.jump(b'\x0f\x87', 'reject')
    c.emit(bytes.fromhex('81 7b 20 00 08 00 00')); c.jump(b'\x0f\x87', 'reject')
    c.emit(bytes.fromhex('81 7b 08 f4 01 00 00')); c.jump(b'\x0f\x87', 'reject')
    c.emit(bytes.fromhex('81 3b f4 01 00 00')); c.jump(b'\x0f\x87', 'reject')
    c.call(base+0x463dd0)
    c.call(base+0x42dd80)
    c.emit(bytes.fromhex('49 89 c4'))
    headers = ((0x210, 0x2c, 0x08), (0x21c, 0x38, 0x14), (0xf0, 0x44, 0x20))
    for source, saved, replacement in headers:
        offset = source.to_bytes(4, 'little')
        c.emit(b'\x49\x8b\x84\x24'+offset + b'\x48\x89\x43'+bytes((saved,)))
        c.emit(b'\x41\x8b\x84\x24'+(source+8).to_bytes(4,'little') + b'\x89\x43'+bytes((saved+8,)))
        c.emit(b'\x48\x8b\x43'+bytes((replacement,)) + b'\x49\x89\x84\x24'+offset)
        c.emit(b'\x8b\x43'+bytes((replacement+8,)) + b'\x41\x89\x84\x24'+(source+8).to_bytes(4,'little'))
    c.emit(bytes.fromhex('31 f6 48 8d 7b 50'))
    c.label('create')
    c.emit(bytes.fromhex('3b 33')); c.jump(b'\x0f\x83', 'retire_old')
    c.emit(bytes.fromhex('f6 47 08 01')); c.jump(b'\x0f\x84', 'next')
    c.emit(bytes.fromhex('8b 0f 31 d2')); c.call(base+0x10a5a10)
    c.emit(bytes.fromhex('89 47 0c 83 f8 ff')); c.jump(b'\x0f\x85', 'next')
    c.emit(bytes.fromhex('f6 47 08 02')); c.jump(b'\x0f\x84', 'retire_new')
    c.label('next')
    c.emit(bytes.fromhex('ff c6 48 83 c7 10')); c.jump(b'\xe9', 'create')

    c.label('retire_old')
    c.emit(bytes.fromhex('c7 43 04 01 00 00 00 48 8d 7b 50'))
    c.label('old_next')
    c.emit(bytes.fromhex('85 f6')); c.jump(b'\x0f\x84', 'unlock')
    c.emit(bytes.fromhex('8b 4f 04 83 f9 ff')); c.jump(b'\x0f\x84', 'advance')
    c.emit(bytes.fromhex('ba 01 00 00 00')); c.call(base+0x10a0b70)
    c.label('advance')
    c.emit(bytes.fromhex('ff ce 48 83 c7 10')); c.jump(b'\xe9', 'old_next')

    c.label('retire_new')
    c.emit(bytes.fromhex('c7 43 04 00 00 00 00 48 8d 7b 50'))
    c.label('new_next')
    c.emit(bytes.fromhex('85 f6')); c.jump(b'\x0f\x84', 'restore')
    c.emit(bytes.fromhex('8b 4f 0c 83 f9 ff')); c.jump(b'\x0f\x84', 'new_advance')
    c.emit(bytes.fromhex('ba 01 00 00 00')); c.call(base+0x10a0b70)
    c.label('new_advance')
    c.emit(bytes.fromhex('ff ce 48 83 c7 10')); c.jump(b'\xe9', 'new_next')
    c.label('restore')
    for destination, saved, _ in headers:
        c.emit(b'\x48\x8b\x43'+bytes((saved,)) + b'\x49\x89\x84\x24'+destination.to_bytes(4,'little'))
        c.emit(b'\x8b\x43'+bytes((saved+8,)) + b'\x41\x89\x84\x24'+(destination+8).to_bytes(4,'little'))
    c.label('unlock')
    c.call(base+0x463ec0)
    c.emit(bytes.fromhex('8b 43 04')); c.jump(b'\xe9', 'done')
    c.label('reject')
    c.emit(bytes.fromhex('31 c0'))
    c.label('done')
    c.emit(bytes.fromhex('48 83 c4 28 41 5c 5f 5e 5b c3'))
    return c.finish()
