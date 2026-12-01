"""Keep Reach TagTest's player input update safe while riding any unit.

The native seat code accepts units, but the input update asks every occupied
parent for its vehicle physics type. Bipeds and giants have no vehicle definition.
Keep the vehicle query for vehicles and return the native no-physics-type
sentinel for other units, without weakening object_get's checks elsewhere.

Installed only in a hash-verified, suspended child; no files or tags are edited.
"""
import struct

SHA256 = 'cbdd8448a87a433b0dffc0de47d06db7a18b4bf868b96b057135daa86790aba8'
SITE = 0x1e380b
RESUME = SITE + 5
OBJECT_GET = 0xd46440
VEHICLE_TYPE = 0xddbb20
VEHICLE_DEFINITION_TYPE = 0xd88670
ORIGINAL = bytes.fromhex('e8 10 83 bf 00')
NO_VEHICLE_TYPE = 16


def supported(image):
    return image.build.sha256 == SHA256


def callback(base, memory):
    from .reach_remote_patch import _Code
    c = _Code(memory)
    # Entered by JMP, using the original caller's frame and shadow space.
    c.emit(bytes.fromhex('ba 03 10 00 00'))  # unit mask: biped | vehicle | giant
    c.call(base + OBJECT_GET)
    c.emit(bytes.fromhex('80 b8 8e 00 00 00 01'))  # actual object type == vehicle
    c.jump(b'\x0f\x85', 'non_vehicle')
    c.emit(bytes.fromhex('8b 08'))  # definition datum; same as VEHICLE_TYPE
    c.call(base + VEHICLE_DEFINITION_TYPE)
    c.rip(b'\xe9', base + RESUME)
    c.label('non_vehicle')
    c.emit(b'\xb8' + struct.pack('<I', NO_VEHICLE_TYPE))
    c.rip(b'\xe9', base + RESUME)
    return c.finish()


def install(process):
    if not supported(process.image):
        return
    base = process.base
    if process.read(base + SITE, len(ORIGINAL)) != ORIGINAL:
        raise ValueError('Reach unit-seat input call differs from the verified build')
    start = (base + process.image.size + 0xffff) & ~0xffff
    memory = None
    for address in range(start, start + 0x4000000, 0x10000):
        memory = process.k.VirtualAllocEx(process.h, address, 0x2000, 0x3000, 4)
        if memory:
            break
    if not memory:
        raise OSError('Cannot allocate Reach unit-seat input fix')
    code = callback(base, memory)
    process.write(memory, code)
    process.write(memory + 0x1000,
                  bytes.fromhex('21 00 00 00') + process.image.runtime_function(SITE))
    # The existing remote bootstrap registers these before gameplay begins.
    records = list(getattr(process, '_object_unwind_records', ()))
    records.append((memory - base, memory + len(code) - base, memory + 0x1000 - base))
    process._object_unwind_records = records
    process.protect(memory, 0x1000, 0x20)
    process.check(process.k.FlushInstructionCache(process.h, memory, 0x1000))
    process.patch(base + SITE, ORIGINAL,
                  b'\xe9' + struct.pack('<i', memory - base - SITE - 5))
