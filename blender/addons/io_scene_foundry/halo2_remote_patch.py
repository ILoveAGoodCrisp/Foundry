"""Process-only x86 H2 remote-command activation and scalar completion capture.

All calls run on native engine update/script threads. Offsets are selected by
the exact EXE hash, never by filename. No script or saved data is migrated.
"""
import struct

from .halo2_remote_patch_data import RUNTIME
from .reach_remote_patch import _Code

MAILBOX_OFFSET = 0x1800
OWNED_ENDPOINT_OFFSET = 0x1020


class _X86(_Code):
    def absolute(self, opcode, address, tail=b''):
        self.emit(opcode + struct.pack('<I', address) + tail)

    def call(self, address):
        self.rip(b'\xe8', address)

    def push(self, value):
        self.emit(b'\x68' + struct.pack('<I', value))

    def integer(self, address, value):
        self.absolute(b'\xc7\x05', address, struct.pack('<I', value))


def _version(c, box):
    c.absolute(b'\xff\x05', box + 28)


def _status(c, box, status):
    _version(c, box)
    c.integer(box + 8, status)
    _version(c, box)


def _complete(c, box):
    # EAX is a live thread datum pointer; its result is at +0x14.
    _version(c, box)
    c.emit(b'\x8b\x40\x14')
    c.absolute(b'\xa3', box + 16)
    c.integer(box + 8, 2)
    _version(c, box)


def bootstrap(p, runtime, base, memory, model_update=0):
    """cdecl update wrapper; all network functions here are also cdecl."""
    state, owned = memory + 0x1000, memory + OWNED_ENDPOINT_OFFSET
    c = _X86(memory)
    c.absolute(b'\xa1', state)
    c.absolute(b'\x3b\x05', state + 4)
    c.jump(b'\x0f\x84', 'poll')
    c.absolute(b'\xa3', state + 4)
    c.call(base + p.disconnect)
    c.absolute(b'\xa1', state + 16)
    c.emit(b'\x85\xc0')
    c.jump(b'\x0f\x84', 'reset')
    c.emit(b'\x50')
    c.call(base + p.delete)
    c.emit(b'\x83\xc4\x04')
    c.label('reset')
    c.integer(state + 16, 0)
    c.integer(owned, 0)
    # Native H2 parser: header cursor -1, total/payload/received counters zero.
    c.integer(base + p.endpoint + 0xc, 0xffffffff)
    for offset in (0x30, 0x34, 0x38):
        c.integer(base + p.endpoint + offset, 0)
    c.absolute(b'\xf7\x05', state + 4, struct.pack('<I', 0x80000000))
    c.jump(b'\x0f\x84', 'update')
    c.call(base + runtime['game_ready'])
    c.emit(b'\x84\xc0')
    c.jump(b'\x0f\x84', 'update')  # The session retries while a map is loading.
    # H2 transport enum: 2 = UDP, 4 = TCP (unlike the later games' 2 = TCP).
    c.emit(b'\x6a\x04')
    c.call(base + p.create)
    c.emit(b'\x83\xc4\x04')
    c.absolute(b'\xa3', state + 16)
    c.emit(b'\x85\xc0')
    c.jump(b'\x0f\x84', 'update')
    c.push(memory + 0x1200)
    c.emit(b'\x50')
    c.call(base + p.connect)
    c.emit(b'\x83\xc4\x08\x84\xc0')
    c.jump(b'\x0f\x84', 'failed')
    c.label('poll')
    c.absolute(b'\xa1', state + 16)
    c.emit(b'\x85\xc0')
    c.jump(b'\x0f\x84', 'update')
    c.push(state + 24)
    c.emit(b'\x50')
    c.call(base + p.poll)
    c.emit(b'\x83\xc4\x08\x84\xc0')
    c.jump(b'\x0f\x84', 'failed')
    c.absolute(b'\x80\x3d', state + 24, b'\x00')
    c.jump(b'\x0f\x84', 'update')
    c.absolute(b'\xa1', state + 16)
    c.absolute(b'\xa3', owned)
    c.absolute(b'\xa3', base + p.endpoint)
    c.jump(b'\xe9', 'clear')
    c.label('failed')
    c.absolute(b'\xff\x35', state + 16)
    c.call(base + p.delete)
    c.emit(b'\x83\xc4\x04')
    c.label('clear')
    c.integer(state + 16, 0)
    c.label('update')
    if model_update:
        c.call(model_update)
    c.rip(b'\xe9', base + p.update)
    return c.finish()


def handler_code(p, base, memory):
    box = memory + MAILBOX_OFFSET
    c = _X86(memory + 0x400)
    c.emit(b'\x55\x8b\xec\x53\x56\x57\x8b\x4d\x08')
    c.emit(b'\x81\x39FDR1')
    c.jump(b'\x0f\x85', 'native')
    c.emit(b'\x80\x79\x14\x3a')
    c.jump(b'\x0f\x85', 'native')
    c.emit(b'\x33\xd2\x33\xff\x8d\x71\x04\xbb\x10\x00\x00\x00')
    c.label('digit')
    c.emit(b'\x0f\xb6\x06\x83\xe8\x41\x83\xf8\x0f')
    c.jump(b'\x0f\x87', 'native')
    c.emit(b'\x0f\xa4\xd7\x04\xc1\xe2\x04\x09\xc2\x46\x4b')
    c.jump(b'\x0f\x85', 'digit')
    _version(c, box)
    c.absolute(b'\x89\x15', box)
    c.absolute(b'\x89\x3d', box + 4)
    for offset, value in ((8, 1), (12, 0), (16, 0), (20, 0xffffffff), (24, 1)):
        c.integer(box + offset, value)
    _version(c, box)
    c.emit(b'\x83\xc1\x15\x51')
    c.call(base + p['handler'])
    c.emit(b'\x83\xc4\x04')
    c.absolute(b'\x83\x3d', box + 24, b'\x01')
    c.jump(b'\x0f\x85', 'done')
    c.emit(b'\x84\xc0')
    c.jump(b'\x0f\x85', 'execution_error')
    _status(c, box, 3)
    c.jump(b'\xe9', 'done')
    c.label('execution_error')
    _status(c, box, 4)
    c.label('done')
    c.integer(box + 24, 0)
    c.emit(b'\xb0\x01\x5f\x5e\x5b\x5d\xc3')
    c.label('native')
    c.emit(b'\x5f\x5e\x5b\x5d')
    c.rip(b'\xe9', base + p['handler'])
    return c.finish()


def _node(c):
    # ECX: initialized data array; EDX: full datum; EAX: returned node pointer.
    # H2 stores a pool-relative data offset at +0x44, not an absolute pointer.
    c.emit(b'\x0f\xb7\xc2\x3b\x41\x38')
    c.jump(b'\x0f\x83', 'bad_type')
    c.emit(b'\x0f\xaf\x41\x24\x8b\x59\x44\x85\xdb')
    c.jump(b'\x0f\x84', 'bad_type')
    c.emit(b'\x01\xcb\x01\xd8\x89\xd3\xc1\xeb\x10\x66\x39\x18')
    c.jump(b'\x0f\x85', 'bad_type')


def evaluate_code(p, base, memory, binding_callback=0):
    box = memory + MAILBOX_OFFSET
    c = _X86(memory + 0x800)
    c.emit(b'\x55\x8b\xec\x83\xec\x04\x53\x56\x57')
    c.absolute(b'\x83\x3d', box + 24, b'\x01')
    c.jump(b'\x0f\x85', 'native')
    c.integer(box + 24, 0)
    _version(c, box)
    c.emit(b'\x8b\x45\x08')
    c.absolute(b'\xa3', box + 20)
    c.absolute(b'\x8b\x0d', base + p['syntax_pool'])
    c.emit(b'\x85\xc9')
    c.jump(b'\x0f\x84', 'bad_type')
    c.emit(b'\x80\x79\x29\x00')
    c.jump(b'\x0f\x84', 'bad_type')
    c.emit(b'\x8b\x55\x0c')
    _node(c)
    c.emit(b'\xf6\x40\x06\x01')
    c.jump(b'\x0f\x85', 'capture_type')
    c.emit(b'\x66\x83\x78\x02\x17')  # H2 inspect is 23 (H3 uses 24).
    c.jump(b'\x0f\x85', 'capture_type')
    c.emit(b'\x89\xc6\x8b\x50\x10')
    _node(c)
    c.emit(b'\x81\x78\x02\x17\x00\x02\x00')
    c.jump(b'\x0f\x85', 'bad_type')
    c.emit(b'\x89\xc7\x8b\x50\x08')
    _node(c)
    c.emit(b'\x0f\xb7\x40\x04\x66\xc7\x46\x02\x00\x00'
           b'\x66\x89\x46\x04\x66\xc7\x47\x02\x00\x00')
    c.jump(b'\xe9', 'publish_type')
    c.label('capture_type')
    c.emit(b'\x0f\xb7\x40\x04')
    c.label('publish_type')
    c.absolute(b'\xa3', box + 12)
    c.jump(b'\xe9', 'typed')
    c.label('bad_type')
    c.integer(box + 8, 4)
    c.label('typed')
    if binding_callback:
        c.push(box)
        c.emit(b'\xff\x75\x0c')
        c.call(binding_callback)
        c.emit(b'\x83\xc4\x08')
    _version(c, box)
    c.emit(b'\xff\x75\x10\xff\x75\x0c\xff\x75\x08')
    c.call(base + p['evaluate'])  # void cdecl(thread datum, syntax datum, destination*)
    c.emit(b'\x83\xc4\x0c\x89\x45\xfc')
    c.absolute(b'\x83\x3d', box + 8, b'\x01')
    c.jump(b'\x0f\x85', 'done')
    c.emit(b'\xff\x75\x08')
    c.absolute(b'\xff\x35', base + p['thread_pool'])
    c.call(base + p['datum_get'])
    c.emit(b'\x83\xc4\x08\xf6\x40\x03\x01')
    c.jump(b'\x0f\x85', 'done')
    _complete(c, box)
    c.label('done')
    c.emit(b'\x8b\x45\xfc\x5f\x5e\x5b\x8b\xe5\x5d\xc3')
    c.label('native')
    c.emit(b'\x5f\x5e\x5b\x8b\xe5\x5d')
    c.rip(b'\xe9', base + p['evaluate'])
    return c.finish()


def completion_code(p, base, memory):
    box = memory + MAILBOX_OFFSET
    c = _X86(memory + 0xc00)
    c.emit(b'\x55\x8b\xec')
    c.absolute(b'\x83\x3d', box + 8, b'\x01')
    c.jump(b'\x0f\x85', 'native')
    c.emit(b'\x8b\x45\x08')
    c.absolute(b'\x3b\x05', box + 20)
    c.jump(b'\x0f\x85', 'native')
    # This exact disposal CALL is reached only on completion/abort. Its caller
    # hs_thread_main holds its abort flag at [native EBP+0xb] in all four builds.
    c.emit(b'\x8b\x45\x00\x80\x78\x0b\x00')
    c.jump(b'\x0f\x85', 'aborted')
    c.emit(b'\xff\x75\x08')
    c.absolute(b'\xff\x35', base + p['thread_pool'])
    c.call(base + p['datum_get'])
    c.emit(b'\x83\xc4\x08')
    _complete(c, box)
    c.jump(b'\xe9', 'native')
    c.label('aborted')
    _status(c, box, 4)
    c.label('native')
    c.emit(b'\x5d')
    c.rip(b'\xe9', base + p['cleanup'])
    return c.finish()


def send_guard_code(p, endpoint, base, memory):
    c = _X86(memory + 0xe00)
    c.absolute(b'\xa1', base + endpoint)
    c.emit(b'\x85\xc0')
    c.jump(b'\x0f\x84', 'native')
    c.absolute(b'\x3b\x05', memory + OWNED_ENDPOINT_OFFSET)
    c.jump(b'\x0f\x85', 'native')
    c.emit(b'\xb8\x01\x00\x00\x00\xc3')
    c.label('native')
    c.rip(b'\xe9', base + p['send'])
    return c.finish()


def install(process, port, memory):
    profile, base = process.image.profile, process.base
    p = RUNTIME[process.image.build.sha256]
    functions = ((0, 0x400, bootstrap(profile, p, base, memory, getattr(process, '_object_update_callback', 0))),
                 (0x400, 0x400, handler_code(p, base, memory)),
                 (0x800, 0x400, evaluate_code(p, base, memory, getattr(process, '_object_binding_callback', 0))),
                 (0xc00, 0x200, completion_code(p, base, memory)),
                 (0xe00, 0x200, send_guard_code(p, profile.endpoint, base, memory)))
    for offset, limit, body in functions:
        if len(body) >= limit:
            raise ValueError('H2 HaloScript hook exceeds its code region')
        process.write(memory + offset, body)
    process.write(memory + 0x1000, struct.pack('<I', 0x80000001))
    # x86 uses normal frame pointers/SEH, not x64 dynamic unwind registration.
    process.write(memory + 0x1008, b'\x01')
    process.write(memory + 0x1200, struct.pack('<I12xHH4x', 0x7f000001, port, 4))
    process.write(memory + 0x1500, b'foundry_remote\0')
    process.protect(memory, 0x1000, 0x20)
    process.check(process.k.FlushInstructionCache(process.h, memory, 0x1000))
    for site, target, offset in ((p['handler_call'], p['handler'], 0x400),
                                 (p['eval_call'], p['evaluate'], 0x800),
                                 (p['cleanup_call'], p['cleanup'], 0xc00),
                                 (p['send_call'], p['send'], 0xe00),
                                 (profile.update_call, profile.update, 0)):
        process.patch(base + site, b'\xe8' + struct.pack('<i', target - site - 5),
                      b'\xe8' + struct.pack('<i', memory + offset - base - site - 5))
