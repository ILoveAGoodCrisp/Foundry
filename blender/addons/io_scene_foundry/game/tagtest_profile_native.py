"""Apply a saved Reach profile in a verified suspended child, memory only.

TagTest's name helper calls the native UTF-16 copy, and its appearance helper
extends the native builder's epilogue. TagPlay inlines that builder into player
spawning: its helper preserves RDI and resumes the original instructions without
changing the stack. Both paths run again after respawns and map changes.

Standalone Reach removed the profile component's available/lifetime credit
readouts. A credit preset replaces those two properties, leaving shared zero
getters alone, and supplies the lifetime scripting value where it exists. This
is a launch preset, not a restoration of the rewards/progression backend.
"""
from dataclasses import dataclass
from pathlib import Path
import struct

from .reach_runtime_patches import identify_build
from .tagtest_profiles import DEFAULT, MODEL_AREAS, EFFECT_AREAS, validate

DIGEST = 'cbdd8448a87a433b0dffc0de47d06db7a18b4bf868b96b057135daa86790aba8'
# File offsets. The verified image maps .text at file offset +0xC00.
PADDING = 0x1566300
NAME_CALL = 0xAD4A1A - 0xC00
APPEARANCE_TAIL = 0x3AB3DA - 0xC00
COPY_WIDE = 0x929E0 - 0xC00
TAIL = bytes.fromhex('48 83 c4 20 5b c3')


@dataclass(frozen=True)
class PlayBuild:
    # File offsets, except the explicitly named RVAs. .text maps at +0xC00;
    # .rdata/.data have different mappings, so pointers use recorded RVAs.
    padding: int
    name_lea: int
    original_name_rva: int
    name_data: int
    name_data_rva: int
    appearance_hook: int
    credit_properties: tuple[int, int]
    original_credit_getter_rva: int
    credit_script: int = 0


PLAY_BUILDS = {
    '450dffe824dde4c9866e4448491b8b41d82995dc93159260a4def07d059e732e': PlayBuild(
        0xED27B4, 0x6995F7, 0x1281928, 0x14ADFC0, 0x14AF7C0, 0xD94D0,
        (0x161C890, 0x161C8E8), 0x5CC8D8, 0x3D20D4),
    '571afb472d766168201f8fdff24b4cc289dfc4de892fd3e8a16fc48c5e1b3467': PlayBuild(
        0xD64EC0, 0x5BF805, 0x10C7388, 0x12A8FC0, 0x12A9FC0, 0xD7870,
        (0x13FF1F0, 0x13FF248), 0x56C0D8),
}
PLAY_PADDING_SIZE = 76
PLAY_CREDIT_HELPER = 58  # The 18-byte credit getter fills the remaining padding.
PLAY_CONTEXT = bytes.fromhex('4c 8d 45 60 8b d0')  # lea r8,[rbp+60]; mov edx,eax
PLAY_CREDIT_SCRIPT = bytes.fromhex('48 8d 4c 24 48 e8 c6 6a ff ff')


def _branch(opcode, source, target):
    return opcode + struct.pack('<i', target - source - 5)


def _appearance(profile, selections, register, *, compact=False):
    appearance = bytearray()
    writes = {}
    def byte(offset, value):
        if type(value) is not int or not 0 <= value < 128:
            raise ValueError('Invalid Reach appearance selection')
        writes[offset] = value
    for offset, attr in ((1, 'primary_color'), (2, 'secondary_color')):
        if getattr(profile, attr) >= 0:
            byte(offset, getattr(profile, attr))
    # The third color byte indexes globals/visor colors, not profile colors.
    # Firefight voice indexes the referenced survival globals' spartan voices.
    for key, offset in (('visor', 3), ('firefight_voice', 0x1a)):
        if key in selections:
            byte(offset, selections[key])
    if profile.body != DEFAULT:
        byte(4, int(profile.body == 'ELITE'))
        # Bit 1 selects the female model; bit 0 selects female dialogue. Keep
        # both in step and preserve every other appearance flag.
        if profile.body == 'SPARTAN_FEMALE':
            appearance.extend((0x80, 0x08 | register, 3))
        else:
            appearance.extend((0x80, 0x20 | register, 0xfc))
    for index, (key, _, _) in enumerate(MODEL_AREAS):
        if key in selections:
            byte(0x10 + index, selections[key])
    for index, (key, _, _) in enumerate(EFFECT_AREAS):
        if key in selections:
            byte(0x18 + index, selections[key])
    # TagPlay has little executable padding. Combine adjacent selected bytes;
    # never overwrite a Game Default field between two selected fields.
    while writes:
        offset = min(writes)
        width = next((n for n in (4, 2) if compact and all(offset+i in writes for i in range(n))), 1)
        values = bytes(writes.pop(offset+i) for i in range(width))
        if width == 1:
            appearance.extend(bytes((0xc6, 0x40 | register, offset)) + values)
        else:
            appearance.extend((b'\x66' if width == 2 else b'') + bytes((0xc7, 0x40 | register, offset)) + values)
    return bytes(appearance)


def _play_records(data, build, profile, selections, *, appearance_only=False):
    def name_reference(target_rva):
        return b'\x4c\x8d\x05' + struct.pack('<i', target_rva - (build.name_lea + 0xc00 + 7))
    original_name = name_reference(build.original_name_rva)
    for offset, original in ((build.padding, bytes(PLAY_PADDING_SIZE)),
                             (build.name_data, bytes(64)),
                             (build.name_lea, original_name),
                             (build.appearance_hook, PLAY_CONTEXT)):
        if data[offset:offset + len(original)] != original:
            raise ValueError('Reach profile instructions differ from the verified build')
    # Keep TagPlay's native formatter and calling convention. The validated
    # gamertag alphabet excludes formatting characters such as percent signs.
    name = (profile.gamertag + '\0').encode('utf-16le').ljust(64, b'\0')
    appearance = _appearance(profile, selections, register=7, compact=True)  # RDI = appearance
    appearance += PLAY_CONTEXT
    appearance += _branch(b'\xe9', build.padding + len(appearance), build.appearance_hook + len(PLAY_CONTEXT))
    limit = PLAY_CREDIT_HELPER if profile.credits >= 0 else PLAY_PADDING_SIZE
    if len(appearance) > limit:
        raise ValueError('Reach profile helper exceeds its verified storage')
    extra = []
    if profile.credits >= 0:
        # CUI property ABI: R8 is c_cui_property_value*. Type 1 = signed long;
        # its value is at +8. Return true in AL. No calls or stack changes.
        helper = bytes.fromhex('41 c7 00 01 00 00 00 41 c7 40 08')
        helper += struct.pack('<i', profile.credits) + b'\xb0\x01\xc3'
        appearance = appearance.ljust(PLAY_CREDIT_HELPER, b'\x90') + helper
        # These hash-verified PE images have a fixed base and no relocations.
        # Redirect only Cookies and TotalCookies; their old getter is shared
        # with unrelated zero-valued properties in the optimized executables.
        original = struct.pack('<Q', 0x140000000 + build.original_credit_getter_rva)
        pointer = struct.pack('<Q', 0x140000000 + build.padding + 0xc00 + PLAY_CREDIT_HELPER)
        extra.extend((offset, pointer, original) for offset in build.credit_properties)
        if build.credit_script:
            # The 2023 callback inlines a zero, then boxes it for HS. Supply a
            # validated int32 directly in EAX before the existing result call.
            extra.append((build.credit_script, b'\xb8' + struct.pack('<i', profile.credits) + b'\x90'*5,
                          PLAY_CREDIT_SCRIPT))
        _verify(data, extra)
    if len(appearance) > PLAY_PADDING_SIZE:
        raise ValueError('Reach profile helper exceeds its verified storage')
    # This text padding follows the font-scale helper and never overlaps it.
    identity = [] if appearance_only else [(build.name_data, name, bytes(64)),
            (build.name_lea, name_reference(build.name_data_rva), original_name)]
    return [*identity, (build.padding, appearance.ljust(PLAY_PADDING_SIZE, b'\0'), bytes(PLAY_PADDING_SIZE)),
            (build.appearance_hook, _branch(b'\xe9', build.appearance_hook, build.padding) + b'\x90', PLAY_CONTEXT), *extra]


def _verify(data, records):
    for offset, replacement, original in records:
        if len(replacement) != len(original) or data[offset:offset + len(original)] != original:
            raise ValueError('Reach profile instructions differ from the verified build')


def _tagtest_credit_records(profile):
    if profile.credits < 0:
        return []
    value = struct.pack('<i', profile.credits)
    return [(0x9D7025, value, bytes(4)), (0x9D7055, value, bytes(4)),
            (0x7A2390, b'\xb8' + value + b'\xc3', bytes.fromhex('33 c0 c3 cc cc cc'))]


def patch_records(path, profile, selections, *, game='reach', tool='tag_test', data=None, appearance_only=False):
    validate(profile)
    if game != 'reach' or tool not in {'tag_test', 'tag_play'}:
        raise ValueError('Saved profiles require Reach TagTest or TagPlay. Choose Game Default for other tools')
    data = Path(path).read_bytes() if data is None else data
    try:
        digest = identify_build(data).sha256
    except ValueError:
        digest = ''
    if tool == 'tag_play' and digest in PLAY_BUILDS:
        return _play_records(data, PLAY_BUILDS[digest], profile, selections, appearance_only=appearance_only)
    if tool != 'tag_test' or digest != DIGEST:
        raise ValueError('Saved profiles are unavailable for this Reach build. Choose Game Default to launch it')
    name_original = _branch(b'\xe8', NAME_CALL, 0xAD4A50 - 0xC00)
    for offset, original in ((PADDING, bytes(256)), (NAME_CALL, name_original), (APPEARANCE_TAIL, TAIL)):
        if data[offset:offset + len(original)] != original:
            raise ValueError('Reach profile instructions differ from the verified build')
    # TagTest copies the validated gamertag without formatting it.
    helper = b'\x48\x8d\x15' + struct.pack('<i', PADDING + 0x20 - PADDING - 7)
    helper += b'\x41\xb8\x20\0\0\0'
    helper += _branch(b'\xe9', PADDING + len(helper), COPY_WIDE)
    payload = bytearray(helper.ljust(0x20, b'\x90'))
    payload += (profile.gamertag + '\0').encode('utf-16le').ljust(64, b'\0')
    appearance = _appearance(profile, selections, register=3) + TAIL  # RBX = appearance
    payload += appearance
    if len(payload) > 256:
        raise ValueError('Reach profile helper exceeds its verified storage')
    payload = bytes(payload).ljust(256, b'\0')
    extra = _tagtest_credit_records(profile)
    _verify(data, extra)
    identity = [] if appearance_only else [(NAME_CALL, _branch(b'\xe8', NAME_CALL, PADDING), name_original)]
    return [(PADDING, payload, bytes(256)), *identity,
            (APPEARANCE_TAIL, _branch(b'\xe9', APPEARANCE_TAIL, PADDING + 0x60) + b'\x90', TAIL), *extra]
