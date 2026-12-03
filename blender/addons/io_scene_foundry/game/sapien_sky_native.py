"""Reach Sapien's single-instance sky refresh, batched on its update thread.

Sapien recreates scenery with source 4 in 1093E80. Its sky constructor
builds the identifier with 10731C0 (type 6, palette index), then uses the
loaded reference at scenario+0x88. Inactive slots have no runtime object.
"""
import struct

from .reach_remote_patch import _Code


HEADER = struct.Struct('<12s12s')
ROW = struct.Struct('<4I')  # Slot, prior tag, replacement tag, preflight handle.
REPLACE = 62
LOOKUP = 63
REKEY = 65
KEY_ROW = struct.Struct('<4IQ')  # Old slot, new slot, scenery datum, padding, resolved object.
LOOKUP_UNWIND = bytes.fromhex('01 04 01 00 04 42 00 00')
REPLACE_UNWIND = bytes.fromhex('01 0f 08 00 0f 32 0b f0 09 e0 07 d0 05 c0 03 70 02 60 01 30')
REKEY_UNWIND = bytes.fromhex('01 07 04 00 07 32 03 70 02 60 01 30')


def lookup_callback(base, start):
    c = _Code(start)
    c.emit(bytes.fromhex('48 83 ec 28 44 8b c1 48 8d 4c 24 20 ba 06 00 00 00'))
    c.call(base + 0x10731c0)
    c.emit(bytes.fromhex('48 8d 4c 24 20'))
    c.call(base + 0x1073950)
    c.emit(bytes.fromhex('48 83 c4 28 c3'))
    return c.finish()


def rekey_callback(base, start, lookup):
    """Move source-4 sky identifiers while retaining their salted handles.

    The native identifier lookup scans objects by type and identifier. Check
    every moved slot before writing any identifier, including empty slots.
    The enclosing exchange publishes the authored rows and selectors next.
    """
    c = _Code(start)
    c.emit(bytes.fromhex('53 56 57 48 83 ec 20'))
    c.emit(bytes.fromhex('8d 42 ff 83 f8 1f')); c.jump(b'\x0f\x87', 'conflict')
    # RBX is the first record, RSI is the cursor, RDI is one past the end.
    c.emit(bytes.fromhex('48 8b d9 48 8b f1 8b c2 48 8d 04 40 48 8d 3c c3'))
    c.label('check')
    c.emit(bytes.fromhex('8b 0e')); c.call(lookup)
    c.emit(bytes.fromhex('83 f8 ff')); c.jump(b'\x0f\x84', 'absent')
    c.emit(bytes.fromhex('8b c8 ba ff ff ff ff')); c.call(base + 0x108e870)
    c.emit(bytes.fromhex('48 85 c0')); c.jump(b'\x0f\x84', 'conflict')
    c.emit(bytes.fromhex('8b 08 3b 4e 08')); c.jump(b'\x0f\x85', 'conflict')
    c.emit(bytes.fromhex('8b 0e 39 88 88 00 00 00')); c.jump(b'\x0f\x85', 'conflict')
    c.emit(bytes.fromhex('81 b8 8c 00 00 00 ff ff 06 04')); c.jump(b'\x0f\x85', 'conflict')
    c.jump(b'\xe9', 'checked')
    c.label('absent')
    c.emit(bytes.fromhex('33 c0'))
    c.label('checked')
    c.emit(bytes.fromhex('48 89 46 10 48 83 c6 18 48 3b f7')); c.jump(b'\x0f\x82', 'check')
    c.emit(bytes.fromhex('48 8b f3'))
    c.label('publish')
    c.emit(bytes.fromhex('48 8b 46 10 48 85 c0')); c.jump(b'\x0f\x84', 'next')
    c.emit(bytes.fromhex('8b 4e 04 89 88 88 00 00 00'))
    c.label('next')
    c.emit(bytes.fromhex('48 83 c6 18 48 3b f7')); c.jump(b'\x0f\x82', 'publish')
    c.emit(bytes.fromhex('b8 01 00 00 00')); c.jump(b'\xe9', 'done')
    c.label('conflict')
    c.emit(bytes.fromhex('b8 03 00 00 00'))
    c.label('done')
    c.emit(bytes.fromhex('48 83 c4 20 5f 5e 5b c3'))
    return c.finish()


def replace_callback(base, start, lookup):
    """Check the affected runtime actors, swap definitions, then refresh them.

    If construction fails, restore the original header and the old skies.
    The enclosing exchange has already guarded the entire authored table
    and runs other property writes only after this callback succeeds.
    """
    c = _Code(start)
    c.emit(bytes.fromhex('53 56 57 41 54 41 55 41 56 41 57 48 83 ec 20'))
    # r15 = scenario block, r14 = request, rbx = first record, rsi = cursor.
    c.emit(bytes.fromhex('4c 8b f9 4c 8b f2 41 8b f8 49 8d 5e 18 48 8b f3'))
    c.emit(bytes.fromhex('83 ff 20')); c.jump(b'\x0f\x87', 'conflict')
    c.emit(bytes.fromhex('44 8b e7 85 ff')); c.jump(b'\x0f\x84', 'swap')
    c.label('preflight')
    c.emit(bytes.fromhex('8b 0e')); c.call(lookup)
    c.emit(bytes.fromhex('89 46 0c 83 f8 ff')); c.jump(b'\x0f\x84', 'checked')
    c.emit(bytes.fromhex('83 7e 08 ff')); c.jump(b'\x0f\x84', 'in_use')
    c.emit(bytes.fromhex('8b c8 ba ff ff ff ff')); c.call(base + 0x108e870)
    c.emit(bytes.fromhex('48 85 c0')); c.jump(b'\x0f\x84', 'conflict')
    c.emit(bytes.fromhex('8b 08 3b 4e 04')); c.jump(b'\x0f\x85', 'conflict')
    c.label('checked')
    c.emit(bytes.fromhex('48 83 c6 10 41 ff cc')); c.jump(b'\x0f\x85', 'preflight')
    c.label('swap')
    c.emit(bytes.fromhex('49 8b 46 0c 49 89 07 41 8b 46 14 41 89 47 08'))
    c.emit(bytes.fromhex('48 8b f3 44 8b e7 85 ff')); c.jump(b'\x0f\x84', 'success')
    c.label('refresh')
    c.emit(bytes.fromhex('8b 4e 0c 83 f9 ff')); c.jump(b'\x0f\x84', 'advance')
    c.call(base + 0x1093e80)
    c.emit(bytes.fromhex('83 f8 ff')); c.jump(b'\x0f\x84', 'rollback')
    c.emit(bytes.fromhex('8b c8 ba ff ff ff ff')); c.call(base + 0x108e870)
    c.emit(bytes.fromhex('48 85 c0')); c.jump(b'\x0f\x84', 'rollback')
    c.emit(bytes.fromhex('8b 08 3b 4e 08')); c.jump(b'\x0f\x85', 'rollback')
    c.label('advance')
    c.emit(bytes.fromhex('48 83 c6 10 41 ff cc')); c.jump(b'\x0f\x85', 'refresh')
    c.label('success')
    c.emit(bytes.fromhex('b8 01 00 00 00')); c.jump(b'\xe9', 'done')
    c.label('conflict')
    c.emit(bytes.fromhex('b8 03 00 00 00')); c.jump(b'\xe9', 'done')
    c.label('in_use')
    c.emit(bytes.fromhex('b8 0e 00 00 00')); c.jump(b'\xe9', 'done')
    c.label('rollback')
    c.emit(bytes.fromhex('49 8b 06 49 89 07 41 8b 46 08 41 89 47 08 45 33 ed'))
    c.label('restore_instance')
    c.emit(bytes.fromhex('83 7e 0c ff')); c.jump(b'\x0f\x84', 'previous')
    c.emit(bytes.fromhex('8b 0e')); c.call(lookup)
    c.emit(bytes.fromhex('83 f8 ff')); c.jump(b'\x0f\x84', 'construct_old')
    c.emit(bytes.fromhex('44 8b e0 8b c8 ba ff ff ff ff')); c.call(base + 0x108e870)
    c.emit(bytes.fromhex('48 85 c0')); c.jump(b'\x0f\x84', 'lost')
    c.emit(bytes.fromhex('8b 08 3b 4e 04')); c.jump(b'\x0f\x84', 'previous')
    c.emit(bytes.fromhex('41 8b cc')); c.call(base + 0x1093e80)
    c.jump(b'\xe9', 'verify_old')
    c.label('construct_old')
    c.emit(bytes.fromhex('8b 0e')); c.call(base + 0x842240)
    c.label('verify_old')
    c.emit(bytes.fromhex('83 f8 ff')); c.jump(b'\x0f\x84', 'lost')
    c.emit(bytes.fromhex('8b c8 ba ff ff ff ff')); c.call(base + 0x108e870)
    c.emit(bytes.fromhex('48 85 c0')); c.jump(b'\x0f\x84', 'lost')
    c.emit(bytes.fromhex('8b 08 3b 4e 04')); c.jump(b'\x0f\x84', 'previous')
    c.label('lost')
    c.emit(bytes.fromhex('41 bd 01 00 00 00'))
    c.label('previous')
    c.emit(bytes.fromhex('48 83 ee 10 48 3b f3')); c.jump(b'\x0f\x83', 'restore_instance')
    c.emit(bytes.fromhex('41 8d 45 0c'))
    c.label('done')
    c.emit(bytes.fromhex('48 83 c4 20 41 5f 41 5e 41 5d 41 5c 5f 5e 5b c3'))
    return c.finish()
