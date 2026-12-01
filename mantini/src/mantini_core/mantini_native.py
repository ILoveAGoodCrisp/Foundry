"""Private, persistent Reach command threads in the Foundry-launched TagTest.

The verified native compiler/evaluator executes on the existing engine thread.
Completion callbacks capture only our salted thread IDs and request tokens. The
global loop_it slot is never claimed or cleared. No executable or tag is saved.
"""
import struct

TAG_TEST = 'cbdd8448a87a433b0dffc0de47d06db7a18b4bf868b96b057135daa86790aba8'
SLOTS = 16
SLOT_OFFSET = 0x1600
RUNNING, DONE, FAILED = 1, 2, 3
PREFIX = 'FMS1'
HEADER_SIZE = 14


def supported(image):
    return image.build.sha256 == TAG_TEST


def encode_start(slot, token, body):
    if type(slot) is not int or not 0 <= slot < SLOTS:
        raise ValueError('Invalid Mantini movement slot')
    if type(token) is not int or not 0 < token < 0x7fffffff:
        raise ValueError('Invalid Mantini movement token')
    digits = ''.join(chr(65 + ((token >> shift) & 15)) for shift in range(28, -1, -4))
    # A non-void root is wrapped in inspect by the native console compiler;
    # that wrapper evaluates arguments without preserving yielding movement.
    return PREFIX + chr(65 + slot) + digits + ':' + f'(begin {body} (sleep 1))'


def handler_code(base, memory):
    from foundry_runtime.reach_remote_patch import _Code
    c = _Code(memory + 0x900)
    # Volatile registers only; preserve slot pointer/token across native calls.
    c.emit(bytes.fromhex('48 83 ec 48'))
    c.emit(b'\x81\x39' + PREFIX.encode('ascii'))
    c.jump(b'\x0f\x85', 'ordinary')
    c.emit(bytes.fromhex('80 79 0d 3a'))
    c.jump(b'\x0f\x85', 'reject')
    c.emit(bytes.fromhex('0f b6 41 04 83 e8 41 83 f8 0f'))
    c.jump(b'\x0f\x87', 'reject')
    c.emit(bytes.fromhex('c1 e0 04'))
    c.rip(b'\x4c\x8d\x15', memory + SLOT_OFFSET)
    c.emit(bytes.fromhex('4c 01 d0 48 89 44 24 20'))
    c.emit(bytes.fromhex('83 78 08 01'))  # Do not replace a running thread.
    c.jump(b'\x0f\x84', 'reject')
    c.emit(bytes.fromhex('45 33 c0 41 b9 05 00 00 00'))
    c.label('digit')
    c.emit(bytes.fromhex('42 0f b6 04 09 83 e8 41 83 f8 0f'))
    c.jump(b'\x0f\x87', 'reject')
    c.emit(bytes.fromhex('41 c1 e0 04 41 09 c0 41 ff c1 41 83 f9 0d'))
    c.jump(b'\x0f\x82', 'digit')
    c.emit(bytes.fromhex('45 85 c0'))
    c.jump(b'\x0f\x8e', 'reject')
    c.emit(bytes.fromhex('48 8b 44 24 20 44 3b 40 04'))
    c.jump(b'\x0f\x86', 'reject')  # A stale request cannot be replayed.
    c.emit(bytes.fromhex('44 89 40 04 44 89 44 24 28 c7 40 08 03 00 00 00 c7 00 ff ff ff ff'))
    c.emit(bytes.fromhex('48 83 c1 0e'))
    c.rip(b'\x4c\x8d\x15', memory + 0x2000)
    c.emit(bytes.fromhex('45 33 c9'))
    c.label('copy')
    c.emit(bytes.fromhex('42 0f b6 04 09 43 88 04 0a 84 c0'))
    c.jump(b'\x0f\x84', 'compile')
    c.emit(bytes.fromhex('41 ff c1 41 81 f9 ef 03 00 00'))  # 1006 body bytes and NUL.
    c.jump(b'\x0f\x82', 'copy')
    c.jump(b'\xe9', 'reject')
    c.label('compile')
    c.rip(b'\x48\x8d\x0d', memory + 0x2000)
    c.call(base + 0x69d130)  # Compile and allocate; does not occupy loop_it.
    c.emit(bytes.fromhex('83 f8 ff'))
    c.jump(b'\x0f\x84', 'reply')
    c.emit(bytes.fromhex('48 8b 54 24 20 89 02 c7 42 08 01 00 00 00 8b c8'))
    c.call(base + 0x3d62b0)  # Execute until this command thread yields/finishes.
    c.label('reply')
    c.emit(bytes.fromhex('8b 4c 24 28 ba 08 00 00 00'))
    c.call(base + 0xace5c0)
    c.emit(bytes.fromhex('b0 01 48 83 c4 48 c3'))
    c.label('reject')
    c.emit(bytes.fromhex('33 c9 ba 08 00 00 00'))
    c.call(base + 0xace5c0)
    c.emit(bytes.fromhex('b0 01 48 83 c4 48 c3'))
    c.label('ordinary')
    c.emit(bytes.fromhex('48 83 c4 48'))
    # Spatial requests share this engine-thread entry; ordinary HaloScript is
    # forwarded to the original handler by the spatial dispatcher.
    from mantini_core.mantini_spatial_native import CODE
    c.emit(b'\xe9' + struct.pack('<i', memory + CODE - (c.address + len(c.data) + 5)))
    return c.finish()


def completion_code(base, memory):
    from foundry_runtime.reach_remote_patch import _Code
    c = _Code(memory + 0xe00)
    c.emit(bytes.fromhex('48 83 ec 38 89 4c 24 20'))
    c.rip(b'\x4c\x8d\x15', memory + SLOT_OFFSET)
    c.emit(bytes.fromhex('41 b9 10 00 00 00'))
    c.label('scan')
    c.emit(bytes.fromhex('41 83 7a 08 01'))
    c.jump(b'\x0f\x85', 'next')
    c.emit(bytes.fromhex('41 3b 0a'))
    c.jump(b'\x0f\x85', 'next')
    c.emit(bytes.fromhex('4c 89 54 24 28'))
    c.call(base + 0x3d60c0)  # Still valid: native deletion follows this callback.
    c.emit(bytes.fromhex('0f b6 40 21 4c 8b 54 24 28 41 89 42 0c 41 c7 02 ff ff ff ff'))
    c.emit(bytes.fromhex('ba 03 00 00 00 a8 40'))
    c.jump(b'\x0f\x85', 'publish')
    c.emit(bytes.fromhex('ba 02 00 00 00'))
    c.label('publish')
    c.emit(bytes.fromhex('41 89 52 08'))  # Publish status last.
    c.jump(b'\xe9', 'done')
    c.label('next')
    c.emit(bytes.fromhex('49 83 c2 10 41 ff c9'))
    c.jump(b'\x0f\x85', 'scan')
    c.label('done')
    c.emit(bytes.fromhex('8b 4c 24 20'))
    c.call(base + 0x69d420)  # Preserve native loop bookkeeping for all threads.
    c.emit(bytes.fromhex('48 83 c4 38 c3'))
    return c.finish()


def install(process, memory):
    if not supported(process.image): raise ValueError('Unsupported Mantini movement runtime')
    base, rel = process.base, memory - process.base
    handler, completion = handler_code(base, memory), completion_code(base, memory)
    if len(handler) > 0x500 or len(completion) > 0x200:
        raise ValueError('Mantini movement code exceeds its allocation')
    for offset, code, table, unwind, descriptor in (
        (0x900, handler, 0x1118, 0x1190, '01 04 01 00 04 82 00 00'),
        (0xe00, completion, 0x1124, 0x11a0, '01 04 01 00 04 62 00 00')):
        process.write(memory + offset, code)
        process.write(memory + table, struct.pack('<III', rel + offset, rel + offset + len(code), rel + unwind))
        process.write(memory + unwind, bytes.fromhex(descriptor))
    for site, target, replacement in ((0xacd2f2, 0x14009b0, memory + 0x900),
        (0x3d3130, 0x69d420, memory + 0xe00), (0x3d5fc9, 0x69d420, memory + 0xe00),
        (0x3d6942, 0x69d420, memory + 0xe00)):
        process.patch(base + site, b'\xe8' + struct.pack('<i', target - site - 5),
                      b'\xe8' + struct.pack('<i', replacement - base - site - 5))
    process.mantini_slots = memory + SLOT_OFFSET


def read_slot(process, slot, token):
    thread, actual, status, result = struct.unpack('<IIII', process.read(process.mantini_slots + slot * 16, 16))
    if actual != token: raise RuntimeError('Movement ownership changed; run the task set again')
    return thread, status, result
