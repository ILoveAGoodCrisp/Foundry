"""H3/ODST engine-thread result capture for their exact verified builds.

Native command 7 still parses and executes the expression. Three call-site
wrappers associate a private request token with its command thread, capture the
compiled root type, and publish the result before native thread disposal. They
never execute script from a Python/remote thread or change saved script data.
"""
import struct

from .halo3_remote_patch_data import RUNTIME
from .odst_remote_patch_data import RUNTIME as ODST_RUNTIME
from .reach_remote_patch import _Code, bootstrap

MAILBOX_OFFSET = 0x1800
OWNED_ENDPOINT_OFFSET = 0x1020
SEND_GUARD_OFFSET = 0xe00
# QWORD request ID; DWORD status, type, value, thread ID, capture flag, version.
# Version is odd during writes. All writers run on the engine script thread.
RUNNING, COMPLETED, COMPILE_ERROR, EXECUTION_ERROR = 1, 2, 3, 4


def _integer(c, address, value):
    c.rip(b'\xc7\x05', address, struct.pack('<I', value))


def _version(c, box):
    c.rip(b'\xff\x05', box + 28)


def _status(c, box, value):
    _version(c, box)
    _integer(c, box + 8, value)
    _version(c, box)


def _complete(c, box):
    # RAX is a valid native command-thread pointer. The destination kind 3 used
    # by runtime_evaluate stores both primitive and function results at +0x14.
    _version(c, box)
    c.emit(b'\x8b\x50\x14')
    c.rip(b'\x89\x15', box + 16)
    _integer(c, box + 8, COMPLETED)
    _version(c, box)


def _node(c):
    # EDX is a datum; R10/R11 are the verified syntax pool/data pointers.
    # Keep the full datum (including its generation) in EDX for native use.
    c.emit(b'\x0f\xb7\xc2\x41\x3b\x42\x3c')
    c.jump(b'\x0f\x83', 'bad_type')
    c.emit(b'\x41\x0f\xaf\x42\x24\x4c\x01\xd8')


def handler_code(p, base, memory):
    box = memory + MAILBOX_OFFSET
    c = _Code(memory + 0x400)
    c.emit(b'\x48\x83\xec\x28')
    # FDR1 + sixteen A..P digits + ':'. No NULs or special HS characters in
    # the token; the native evaluator sees only the expression after it.
    c.emit(b'\x81\x39FDR1')
    c.jump(b'\x0f\x85', 'native')
    c.emit(b'\x80\x79\x14\x3a')
    c.jump(b'\x0f\x85', 'native')
    c.emit(b'\x45\x33\xc9\x48\x8d\x51\x04\x41\xb8\x10\x00\x00\x00')
    c.label('digit')
    c.emit(b'\x0f\xb6\x02\x83\xe8\x41\x83\xf8\x0f')
    c.jump(b'\x0f\x87', 'native')
    c.emit(b'\x49\xc1\xe1\x04\x49\x09\xc1\x48\xff\xc2\x41\xff\xc8')
    c.jump(b'\x0f\x85', 'digit')
    _version(c, box)
    c.rip(b'\x4c\x89\x0d', box)
    _integer(c, box + 8, RUNNING)
    _integer(c, box + 12, 0)
    _integer(c, box + 16, 0)
    _integer(c, box + 20, 0xffffffff)
    _integer(c, box + 24, 1)
    _version(c, box)
    c.emit(b'\x48\x83\xc1\x15')
    c.call(base + p['handler'])
    # Compile rejection never reached the evaluation hook. A successful parse
    # with no thread instead indicates runtime initialization/allocation failure.
    c.rip(b'\x83\x3d', box + 24, b'\x01')
    c.jump(b'\x0f\x85', 'done')
    c.emit(b'\x84\xc0')
    c.jump(b'\x0f\x85', 'execution_error')
    _status(c, box, COMPILE_ERROR)
    c.jump(b'\xe9', 'done')
    c.label('execution_error')
    _status(c, box, EXECUTION_ERROR)
    c.label('done')
    _integer(c, box + 24, 0)
    # A handled compile error has its own reply; keep the native parser alive.
    c.emit(b'\xb0\x01\x48\x83\xc4\x28\xc3')
    c.label('native')
    c.emit(b'\x48\x83\xc4\x28')
    c.rip(b'\xe9', base + p['handler'])
    return c.finish(), 0x28


def evaluate_code(p, base, memory, binding_callback=0):
    box = memory + MAILBOX_OFFSET
    c = _Code(memory + 0x800)
    c.emit(b'\x48\x83\xec\x48')
    c.rip(b'\x83\x3d', box + 24, b'\x01')
    c.jump(b'\x0f\x85', 'native')
    c.emit(b'\x89\x4c\x24\x20\x89\x54\x24\x24'
           b'\x44\x89\x44\x24\x28\x4c\x89\x4c\x24\x30')
    _integer(c, box + 24, 0)  # Claim only the root expression, never nested work.
    _version(c, box)
    c.rip(b'\x89\x0d', box + 20)
    c.rip(b'\x4c\x8b\x15', base + p['syntax_pool'])
    c.emit(b'\x4d\x85\xd2')
    c.jump(b'\x0f\x84', 'bad_type')
    c.emit(b'\x41\x80\x7a\x29\x00')
    c.jump(b'\x0f\x84', 'bad_type')
    c.emit(b'\x4d\x8b\x5a\x48\x4d\x85\xdb')
    c.jump(b'\x0f\x84', 'bad_type')
    _node(c)
    # H3/ODST's command compiler implicitly wraps every expression in (inspect ...)
    # and compiles that outer call as void. Its argument has already been parsed
    # with its natural type. Change only this transient wrapper to a typed begin
    # so the command thread retains that value and still takes the native
    # function-completion/cleanup path, even for a primitive or global argument.
    # An explicit user-written inspect inside this wrapper remains void.
    c.emit(b'\xf6\x40\x06\x01')
    c.jump(b'\x0f\x85', 'capture_type')
    c.emit(b'\x66\x83\x78\x02\x18')
    c.jump(b'\x0f\x85', 'capture_type')
    c.emit(b'\x48\x89\x44\x24\x38')
    c.emit(b'\x8b\x50\x10')
    _node(c)
    c.emit(b'\x81\x78\x02\x18\x00\x02\x00')  # function index 24, function-name type 2
    c.jump(b'\x0f\x85', 'bad_type')
    c.emit(b'\x49\x89\xc0')
    c.emit(b'\x8b\x50\x08')
    _node(c)
    c.emit(b'\x0f\xb7\x40\x04\x48\x8b\x54\x24\x38')
    c.emit(b'\x66\xc7\x42\x02\x00\x00\x66\x89\x42\x04')
    c.emit(b'\x66\x41\xc7\x40\x02\x00\x00')  # begin is function index 0 in these builds.
    c.jump(b'\xe9', 'publish_type')
    c.label('capture_type')
    c.emit(b'\x0f\xb7\x40\x04')
    c.label('publish_type')
    c.rip(b'\x89\x05', box + 12)
    c.jump(b'\xe9', 'typed')
    c.label('bad_type')
    _integer(c, box + 8, EXECUTION_ERROR)
    c.label('typed')
    if binding_callback:
        c.emit(b'\x8b\x4c\x24\x24')
        c.rip(b'\x48\x8d\x15', box)
        c.call(binding_callback)
    _version(c, box)
    c.emit(b'\x8b\x4c\x24\x20\x8b\x54\x24\x24'
           b'\x44\x8b\x44\x24\x28\x4c\x8b\x4c\x24\x30')
    c.call(base + p['evaluate'])
    c.emit(b'\x89\x44\x24\x38')
    c.rip(b'\x83\x3d', box + 8, bytes([RUNNING]))
    c.jump(b'\x0f\x85', 'done')
    c.emit(b'\x84\xc0')
    c.jump(b'\x0f\x84', 'failed')
    c.emit(b'\x8b\x4c\x24\x20')
    c.call(base + p['thread_get'])
    c.emit(b'\xf6\x40\x1d\x01')
    c.jump(b'\x0f\x85', 'done')  # A function is handled by thread_main later.
    _complete(c, box)
    c.jump(b'\xe9', 'done')
    c.label('failed')
    _status(c, box, EXECUTION_ERROR)
    c.label('done')
    c.emit(b'\x8b\x44\x24\x38\x48\x83\xc4\x48\xc3')
    c.label('native')
    c.emit(b'\x48\x83\xc4\x48')
    c.rip(b'\xe9', base + p['evaluate'])
    return c.finish(), 0x48


def completion_code(p, base, memory):
    box = memory + MAILBOX_OFFSET
    c = _Code(memory + 0xc00)
    c.emit(b'\x48\x83\xec\x38')
    c.emit(b'\x89\x4c\x24\x20\x89\x54\x24\x24')
    c.rip(b'\x83\x3d', box + 8, bytes([RUNNING]))
    c.jump(b'\x0f\x85', 'native')
    c.rip(b'\x3b\x0d', box + 20)
    c.jump(b'\x0f\x85', 'native')  # Other scripts and abandoned requests.
    c.call(base + p['thread_get'])
    c.emit(b'\xf6\x40\x1d\x40')
    c.jump(b'\x0f\x85', 'aborted')
    _complete(c, box)
    c.jump(b'\xe9', 'native')
    c.label('aborted')
    _status(c, box, EXECUTION_ERROR)
    c.label('native')
    c.emit(b'\x8b\x4c\x24\x20\x8b\x54\x24\x24\x48\x83\xc4\x38')
    c.rip(b'\xe9', base + p['cleanup'])
    return c.finish(), 0x38


def send_guard_code(p, endpoint, base, memory):
    """Discard native outgoing packets only for the endpoint owned by Foundry.

    H3's native framed sender reserves 0x800470 stack bytes even for an empty
    payload. All four tools reserve only 1 MiB for their main thread; Sapien's
    automatic camera updates reach this sender as soon as a map loads. Foundry
    needs only incoming command 7 and the result mailbox, not native outgoing
    camera/debug packets. ODST's sender uses a heap buffer, but those outgoing
    packets are likewise unnecessary for Foundry. Report them consumed without entering the
    sender. Unrelated native endpoints retain the original send path.

    This leaf changes no stack or nonvolatile registers, so it requires no
    unwind-table entry. The native fallback is a tail jump with intact arguments.
    """
    c = _Code(memory + SEND_GUARD_OFFSET)
    c.rip(b'\x48\x8b\x05', base + endpoint)
    c.emit(b'\x48\x85\xc0')
    c.jump(b'\x0f\x84', 'native')
    c.rip(b'\x48\x3b\x05', memory + OWNED_ENDPOINT_OFFSET)
    c.jump(b'\x0f\x85', 'native')
    c.emit(b'\xb8\x01\x00\x00\x00\xc3')
    c.label('native')
    c.rip(b'\xe9', base + p['send'])
    return c.finish()


def install(process, port, memory, register_unwind):
    profile, base = process.image.profile, process.base
    p = {'halo3': RUNTIME, 'halo3odst': ODST_RUNTIME}[profile.game][profile.tool]
    extra_records = getattr(process, '_object_unwind_records', ())
    code = bootstrap(profile, base, memory, register_unwind, unwind_table=0x1600, unwind_count=4 + len(extra_records),
                     owned_endpoint=memory + OWNED_ENDPOINT_OFFSET,
                     model_update=getattr(process, '_object_update_callback', 0))
    functions = [(0, code, 0x28), (0x400, *handler_code(p, base, memory)),
                 (0x800, *evaluate_code(p, base, memory, getattr(process, '_object_binding_callback', 0))),
                 (0xc00, *completion_code(p, base, memory))]
    records = list(extra_records)
    for index, (offset, body, stack) in enumerate(functions):
        limit = SEND_GUARD_OFFSET - offset if offset == 0xc00 else 0x400
        if len(body) >= limit:
            raise ValueError('H3/ODST HaloScript hook exceeds its code region')
        process.write(memory + offset, body)
        unwind = memory + 0x1680 + index * 0x10
        # All wrappers have a single four-byte SUB RSP prologue and preserve
        # nonvolatile registers by leaving them untouched.
        process.write(unwind, bytes([1, 4, 1, 0, 4, ((stack // 8 - 1) << 4) | 2, 0, 0]))
        records.append((memory + offset - base, memory + offset + len(body) - base, unwind - base))
    for index, record in enumerate(sorted(records)):
        process.write(memory + 0x1600 + index * 12, struct.pack('<III', *record))
    guard = send_guard_code(p, profile.endpoint, base, memory)
    if len(guard) >= 0x1000 - SEND_GUARD_OFFSET:
        raise ValueError('H3/ODST HaloScript send guard exceeds its code region')
    process.write(memory + SEND_GUARD_OFFSET, guard)
    process.write(memory + 0x1000, struct.pack('<I', 0x80000001))
    process.write(memory + 0x1200, struct.pack('<I12xHH4x', 0x7f000001, port, 4))
    process.write(memory + 0x1500, b'foundry_remote\0')
    process.protect(memory, 0x1000, 0x20)
    process.check(process.k.FlushInstructionCache(process.h, memory, 0x1000))
    for site, target, offset in ((p['handler_call'], p['handler'], 0x400),
                                 (p['eval_call'], p['evaluate'], 0x800),
                                 (p['cleanup_call'], p['cleanup'], 0xc00),
                                 (p['send_call'], p['send'], SEND_GUARD_OFFSET),
                                 (profile.update_call, profile.update, 0)):
        process.patch(base + site, b'\xe8' + struct.pack('<i', target - site - 5),
                      b'\xe8' + struct.pack('<i', memory + offset - base - site - 5))
