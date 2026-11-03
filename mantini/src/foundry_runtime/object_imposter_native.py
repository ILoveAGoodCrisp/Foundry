"""Restore H4 TagTest's stubbed object_snapshot callback in the owned child.

The renderer is present, but the registered HS callback is an empty return.
The scheduling adapter uses H4's native tag loader, render synchronization and
screenshot initialization. Its snapshot allocator also needs the transform
compression step present in 2AMP; otherwise the renderer reads float matrices
as packed matrices and captures no geometry.
"""
import struct

H4_TAG_TEST = 'b7468db9fd160b035c329540ee0b0d47bcf609e1ba6e85ae4f204b70661113a6'
BINDING = (0x2AE7A8, bytes.fromhex('4c8d05b18bd5ff'))
SKINNING_CALL = (0x90F7B6, bytes.fromhex('e8e5f8ffff'))
STATUS_OFFSET = 0x1680
UNWIND = bytes.fromhex('01 07 02 00 07 01 29 00')  # sub rsp, 0x148
SKINNING_UNWIND = bytes.fromhex('01 04 01 00 04 62 00 00')  # sub rsp, 0x38


def supported(image):
    return image.build.sha256 == H4_TAG_TEST


def skinning_allocator(base, address):
    """Finish the object-only palette with the game's own in-place compressor.

    Keep all 256 identity matrices initialized by the native allocator. This
    repairs both rigid and skinned meshes without changing the shared draw
    routine or the instance-imposter path, which already supplies packed data.
    """
    from foundry_runtime.reach_remote_patch import _Code
    c = _Code(address)
    c.emit(bytes.fromhex('48 83 ec 38'))
    c.call(base + 0x90F0A0)
    c.emit(bytes.fromhex('83 f8 ff'))
    c.jump(b'\x0f\x84', 'done')
    c.emit(bytes.fromhex('89 44 24 20 8b c8'))
    c.call(base + 0x845A80)  # frame-memory handle -> palette address
    c.emit(bytes.fromhex('48 8b d0 b9 00 01 00 00'))
    c.call(base + 0x791490)  # compress all 256 matrices, including range header
    c.emit(bytes.fromhex('8b 44 24 20'))
    c.label('done')
    c.emit(bytes.fromhex('48 83 c4 38 c3'))
    return c.finish()


def callback(base, address, status):
    from foundry_runtime.reach_remote_patch import _Code
    c = _Code(address)
    c.emit(bytes.fromhex('48 81 ec 48 01 00 00'))
    c.emit(bytes.fromhex('89 4c 24 20'))  # task index, preserved across native calls
    c.emit(bytes.fromhex('48 89 54 24 28'))  # keep the original model filename
    c.rip(b'\xc7\x05', status, struct.pack('<I', 2))  # failed unless scheduled
    c.emit(bytes.fromhex('48 85 d2'))
    c.jump(b'\x0f\x84', 'done')
    c.rip(b'\xc6\x05', base + 0x24A4A10, b'\x00')
    c.emit(bytes.fromhex('48 8d 4c 24 40 41 b8 00 01 00 00'))
    c.call(base + 0x073DB0)  # bounded path copy
    c.emit(bytes.fromhex('48 8d 4c 24 40 ba 2e 00 00 00'))
    c.call(base + 0xFEDEE0)  # strchr: strip optional .model, as in Reach
    c.emit(bytes.fromhex('48 85 c0'))
    c.jump(b'\x0f\x84', 'load')
    c.emit(bytes.fromhex('c6 00 00'))
    c.label('load')
    c.emit(bytes.fromhex('48 8d 54 24 40 b9 74 6d 6c 68 45 33 c0'))
    c.call(base + 0x0A5300)  # tag load/lookup (hlmt, path, flags=0)
    c.emit(bytes.fromhex('83 f8 ff'))
    c.jump(b'\x0f\x84', 'done')
    c.emit(bytes.fromhex('89 44 24 24'))
    c.call(base + 0x1860C0)
    c.call(base + 0x1865C0)
    c.rip(b'\x0f\xb7\x0d', base + 0x246EA70)
    c.rip(b'\x0f\xb7\x15', base + 0x246EA74)
    c.emit(bytes.fromhex('4c 8b 44 24 28'))
    c.call(base + 0x653DE0)
    c.emit(bytes.fromhex('84 c0'))
    c.jump(b'\x0f\x84', 'done')
    c.emit(bytes.fromhex('8b 44 24 24'))
    c.rip(b'\x89\x05', base + 0x5323A10)  # model datum
    c.emit(bytes.fromhex('33 c9 8b 54 24 20 85 d2 0f 4f ca b8 0f 27 00 00 3b c8 0f 4c c1'))
    c.rip(b'\x89\x05', base + 0x5323A0C)  # clamp task to 0..9999
    c.rip(b'\xc6\x05', base + 0x5323790, b'\x01')
    c.emit(bytes.fromhex('f0 83 0c 24 00'))  # native publication barrier
    c.rip(b'\xc6\x05', base + 0x5323A09, b'\x01')
    c.rip(b'\xc7\x05', status, struct.pack('<I', 1))
    c.label('done')
    c.emit(bytes.fromhex('48 81 c4 48 01 00 00 c3'))
    return c.finish()


def install(process, memory):
    if not supported(process.image):
        raise ValueError('No verified H4 object_snapshot callback for this build')
    code = callback(process.base, memory + 0x900, memory + STATUS_OFFSET)
    skinning = skinning_allocator(process.base, memory + 0xC00)
    if len(code) > 0x300 or len(skinning) > 0x300:
        raise ValueError('object_snapshot helpers exceed their reserved space')
    process.write(memory + 0x900, code)
    relative = memory - process.base
    process.write(memory + 0x1118, struct.pack('<III', relative + 0x900,
                                             relative + 0x900 + len(code), relative + 0x1190))
    process.write(memory + 0x1190, UNWIND)
    rva, old = BINDING
    process.patch(process.base + rva, old,
                  old[:3] + struct.pack('<i', memory + 0x900 - process.base - rva - 7))
    process.write(memory + 0xC00, skinning)
    process.write(memory + 0x1124, struct.pack('<III', relative + 0xC00,
                                             relative + 0xC00 + len(skinning), relative + 0x11A0))
    process.write(memory + 0x11A0, SKINNING_UNWIND)
    rva, old = SKINNING_CALL
    process.patch(process.base + rva, old,
                  b'\xe8' + struct.pack('<i', memory + 0xC00 - process.base - rva - 5))
    process.object_snapshot_status = memory + STATUS_OFFSET
