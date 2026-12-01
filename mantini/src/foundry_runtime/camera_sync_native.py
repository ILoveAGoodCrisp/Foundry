"""Reuse active camera directors during native camera pose updates.

ODST/Reach/H4/2AMP reconstruct a director on every received camera pose. Its
constructor resets the camera before the normal mode setter checks it, causing
repeated flying-camera transitions. Guard only those calls in the pose setter;
ordinary game/editor camera changes still use their original code.
"""
from dataclasses import dataclass
import struct

from foundry_runtime.reach_remote_patch import _Code


@dataclass(frozen=True)
class Guard:
    site: int
    target: int
    vtable: int
    mode: int
    tls: int = 0
    stride: int = 0


# RVAs in the same hash-verified images used by HaloScript connections. A zero
# TLS offset means RCX already points to the director; optimized Play builds
# pass an output-user index in ECX and use static TLS slot zero instead.
PROFILES = {
    'cbdd8448a87a433b0dffc0de47d06db7a18b4bf868b96b057135daa86790aba8': (  # Reach TagTest
        Guard(0x1dc2c5, 0x515010, 0x1738a60, 5), Guard(0x1dc2e5, 0x512110, 0x1738630, 3),
    ),
    'c3c9521c7f5ee6669807072e97f5298a26b84de84153c11605baff9958fc1718': (  # Reach Sapien
        Guard(0x4cda65, 0x44d5e0, 0x18e7378, 5), Guard(0x4cda85, 0x7b5c20, 0x1a04e10, 3),
    ),
    '450dffe824dde4c9866e4448491b8b41d82995dc93159260a4def07d059e732e': (  # Reach TagPlay
        Guard(0x14cb58, 0x14c7ec, 0x10ffad8, 3, 0x1b0, 0x1ac),
    ),
    '1fda21569b38c189ec88124c1a682dcced8fbee11acfd4d2605f46663b26175b': (  # Reach Sapien Play
        Guard(0x3ab46a, 0x3ab0b8, 0x1378168, 5, 0x1b8, 0x1ac),
        Guard(0x3ab471, 0x3ab0b8, 0x135d9b0, 3, 0x1b8, 0x1ac),
    ),
    'b7468db9fd160b035c329540ee0b0d47bcf609e1ba6e85ae4f204b70661113a6': (  # H4 TagTest
        Guard(0x21b925, 0x5ba2b0, 0x1ab5eb8, 5), Guard(0x21b945, 0x5b7470, 0x1ab5a80, 3),
    ),
    '21f1d17be5a50ed8c3b3ad4cca8bf549efc59531a8c5083a48047e503deb49ce': (  # H4 Sapien
        Guard(0x539185, 0x50e9c0, 0x1baead8, 5), Guard(0x5391a5, 0x94a180, 0x1d2dd40, 3),
    ),
    'b796a1249004ad1c1a7b1e482a4a92c57f4c6e342e1d769dbb25f69ebc6709a8': (  # H4 TagPlay
        Guard(0x1c6471, 0x1c6174, 0x177c778, 3, 0x170, 0x1d0),
    ),
    'f305674c1ba7417818f23d31c6161ca38e643aa3401b9f98fd6a1ff92656081a': (  # H4 Sapien Play
        Guard(0x4e5042, 0x4e4d08, 0x19d9f28, 5, 0x178, 0x1d0),
        Guard(0x4e504e, 0x4e4d08, 0x19d9568, 3, 0x178, 0x1d0),
    ),
    'dfb6c46be223bb13bc7daaf294c2063bf240c8200d7c4f59d6f9e7a67a204a47': (  # 2AMP TagTest
        Guard(0x217595, 0x5b7110, 0x1ab63c8, 5), Guard(0x2175b5, 0x5b42d0, 0x1ab5f90, 3),
    ),
    'fffdf8f38293e9ea0bd7de09764f12e81ffba387e5e60b48be62b79b613160a8': (  # 2AMP Sapien
        Guard(0x537725, 0x50cb50, 0x1baf948, 5), Guard(0x537745, 0x9487c0, 0x1d30990, 3),
    ),
    'cbacb4f6c5e91948f3eeb16b1422931470221eb16de4670a8f8578015bbb465b': (  # 2AMP TagPlay
        Guard(0x1c3e89, 0x1c3b8c, 0x1780a78, 3, 0x170, 0x1d0),
    ),
    'a6696dea73b42c606c77eed5d73f60b4030eea1bcdce41bce4364543dd95b772': (  # 2AMP Sapien Play
        Guard(0x4e31c2, 0x4e2e88, 0x19df860, 5, 0x178, 0x1d0),
        Guard(0x4e31ce, 0x4e2e88, 0x19dee80, 3, 0x178, 0x1d0),
    ),
    '354ec94158aecce3e9d0f6463023ad5fa6d2afe49b390e6067ebc17465c63c2d': (  # ODST TagTest
        Guard(0x442d70, 0x6a9230, 0x11f1e88, 3),
    ),
    'ecc54b409fd2c35c32d76598b8bdf7119150f2ebac559242daf884fe527d8f1c': (  # ODST Sapien
        Guard(0x48c820, 0x726be0, 0x1070620, 3),
    ),
    '939d481ef50f3f85e561f99007abba877cca13bcc9dbcf53004d34d28a0dc521': (  # ODST TagPlay
        Guard(0x422820, 0x69e370, 0x11dfe48, 3),
    ),
    'c05d0d6958ec69e93b3c04f65160ec97a2ae45c72481f4e4d515796f3293cb35': (  # ODST Sapien Play
        Guard(0x472a10, 0x71a590, 0x10572b0, 3),
    ),
}

# ODST's TagTest pose setter selects the static camera, whose update restores
# its previous observer position. Select its flying camera so the supplied pose
# persists. This affects only explicit camera transfers, not player handoff.
FLYING_CAMERA_PATCHES = {
    '354ec94158aecce3e9d0f6463023ad5fa6d2afe49b390e6067ebc17465c63c2d': 0x442dcd,
}


def guard_code(profile, base, address):
    """Leaf guard: preserve arguments, reuse the director, or tail-call native.

    No stack or nonvolatile registers change, so no added unwind entry is
    needed. Returning from this call continues the original pose/FOV writes.
    """
    p = profile
    c = _Code(address)
    if p.tls:
        c.emit(bytes.fromhex('65 48 8b 04 25 58 00 00 00 48 8b 00'))
        c.emit(b'\x48\x8b\x80' + struct.pack('<I', p.tls))
        c.emit(b'\x48\x85\xc0')
        c.jump(b'\x0f\x84', 'native')
        c.emit(b'\x4c\x69\xd1' + struct.pack('<I', p.stride))  # R10 = user * director size
        c.emit(b'\x4c\x01\xd0')
    else:
        c.emit(b'\x48\x8b\xc1')  # RAX = existing director
    c.rip(b'\x4c\x8d\x15', base + p.vtable)
    c.emit(b'\x4c\x39\x10')
    c.jump(b'\x0f\x85', 'native')
    if p.mode == 5:
        # Editor directors must already have a flying camera (mode 2). These
        # verified vtables return their mode with MOV EAX, imm32; RET. A different
        # camera uses the original constructor, which performs the real switch.
        c.emit(bytes.fromhex('48 8b 40 08 48 8b 00 81 38 b8 02 00 00'))
        c.jump(b'\x0f\x85', 'native')
        c.emit(bytes.fromhex('66 81 78 04 00 c3'))
        c.jump(b'\x0f\x85', 'native')
    # Debug directors retain their native camera-mode check immediately after
    # this call; avoiding reconstruction lets that check see the actual mode.
    if not p.tls:
        c.emit(b'\x48\x8b\xc1')
    c.emit(b'\xc3')
    c.label('native')
    c.rip(b'\xe9', base + p.target)
    return c.finish()


def install(process):
    guards = PROFILES.get(process.image.build.sha256)
    if guards is None:
        return  # H2/H3 already check the camera mode without rebuilding it.
    base = process.base
    flying = FLYING_CAMERA_PATCHES.get(process.image.build.sha256)
    if flying is not None and process.read(base + flying, 2) != b'\x33\xd2':
        raise ValueError('Camera Sync flying-camera selection differs from the verified build')
    originals = [b'\xe8' + struct.pack('<i', p.target - p.site - 5) for p in guards]
    for p, original in zip(guards, originals):
        if process.read(base + p.site, 5) != original:
            raise ValueError('Camera Sync director call differs from the verified build')
    start = (base + process.image.size + 0xffff) & ~0xffff
    memory = None
    for address in range(start, start + 0x4000000, 0x10000):
        memory = process.k.VirtualAllocEx(process.h, address, 0x1000, 0x3000, 4)
        if memory:
            break
    if not memory:
        raise OSError('Cannot allocate Camera Sync director guard')
    for index, p in enumerate(guards):
        code = guard_code(p, base, memory + index * 0x100)
        if len(code) > 0x100:
            raise ValueError('Camera Sync director guard exceeds its code region')
        process.write(memory + index * 0x100, code)
    process.protect(memory, 0x1000, 0x20)
    process.check(process.k.FlushInstructionCache(process.h, memory, 0x1000))
    for index, (p, original) in enumerate(zip(guards, originals)):
        replacement = b'\xe8' + struct.pack('<i', memory + index * 0x100 - base - p.site - 5)
        process.patch(base + p.site, original, replacement)
    if flying is not None:
        process.patch(base + flying, b'\x33\xd2', b'\xb2\x01')
