"""Restore player grab candidates in verified H4 and 2AMP editor processes."""
import hashlib
from pathlib import Path
import struct
from typing import NamedTuple


class _Build(NamedTuple):
    game: str
    tool: str
    seat: int
    dispatch: int
    padding: int
    can_grab: int
    visible: int
    crate_prompt: int
    auto_select: int
    select_weapon: int


# RVAs. The last mapped .text page has room for the helpers in all four
# images. Both launchers translate file offsets using the section's raw size.
_PROFILES = {
    'b7468db9fd160b035c329540ee0b0d47bcf609e1ba6e85ae4f204b70661113a6':
        _Build('halo4', 'tag_test', 0xE76ABB, 0x1C4F49, 0x1863A10, 0xF4F9A0, 0xE6C470, 0x9360A5,
               0x22C626, 0xE81950),
    '21f1d17be5a50ed8c3b3ad4cca8bf549efc59531a8c5083a48047e503deb49ce':
        _Build('halo4', 'sapien', 0x11C6D2B, 0x491099, 0x1A45B20, 0x131B5F0, 0x11BC6E0, 0xCD7195,
               0x667866, 0x11D1BC0),
    'dfb6c46be223bb13bc7daaf294c2063bf240c8200d7c4f59d6f9e7a67a204a47':
        _Build('halo2a', 'tag_test', 0xE75C7B, 0x1C01D9, 0x1862C20, 0xF4F620, 0xE6B5D0, 0x934003,
               0x22833E, 0xE80A20),
    'fffdf8f38293e9ea0bd7de09764f12e81ffba387e5e60b48be62b79b613160a8':
        _Build('halo2a', 'sapien', 0x11F5F7B, 0x480C29, 0x1A466F0, 0x131A890, 0x11EB8D0, 0xCD6833,
               0x6657CE, 0x1200D20),
}
_TEXT_BIAS = 0x1000 - 0x400

# The boarding branch precedes TEST R12B,R12B. Keep its flags across MOV,
# select ordinary seat result 3 or grab result 5, then resume native scoring.
_SEAT = bytes.fromhex('0f 85 21 01 00 00 be 03 00 00 00')
_SELECT_SEAT = bytes.fromhex('be 03 00 00 00 74 04 40 b6 05 90')

# Position-independent distance calculation from the original proximity
# loop. COMISS compares (object radius + 0.75)^2 with squared distance.
_RANGE = bytes.fromhex(
    'f3410f105d4c f30f58df f3410f104d40 f30f5c4d90 f3410f105544 f30f5c5594 '
    'f3410f104548 f30f5c4598 f30f59d2 f30f59c9 f30f58d1 f30f59c0 f30f58d0 '
    'f30f59db 0f2fda')
_DISPATCH = bytes.fromhex('74 4c') + _RANGE + bytes.fromhex('0f 82 e6 02 00 00')


def _branch(code, start, opcode, target):
    code.extend(bytes.fromhex(opcode))
    code.extend(struct.pack('<i', target - (start + len(code) + 4)))


def _crate_code(build):
    # All helpers are leaves. Keep the original frame and unwind information
    # for all calls. RET preserves the first helper's comparison flags.
    helpers = _RANGE + b'\xc3'
    check = build.padding + len(helpers)
    guard = bytearray()
    exits = []

    def reject_if(test, jump=0x75):
        guard.extend(test)
        guard.extend((jump, 0))
        exits.append(len(guard) - 1)

    # CALL puts the caller's locals eight bytes higher relative to RSP.
    guard.extend(bytes.fromhex('48 8b 44 24 60'))        # controlled unit
    reject_if(bytes.fromhex('80 b8 b2 00 00 00 00'))    # only bipeds
    reject_if(bytes.fromhex('83 78 24 ff'))             # player has a parent
    reject_if(bytes.fromhex('41 83 7d 24 ff'))          # crate has a parent
    guard.extend(bytes.fromhex('48 8b 44 24 68'))        # player datum
    reject_if(bytes.fromhex('f6 40 09 40'))             # player flag 14, as for seats
    reject_if(_RANGE, 0x72)                             # out of reach
    guard.extend(bytes.fromhex('8b 48 2c 8b d3'))        # unit and crate handles
    _branch(guard, check, 'e9', build.can_grab)         # tail call, result in AL
    for index in exits:
        struct.pack_into('<b', guard, index, len(guard) - index - 1)
    guard.extend(bytes.fromhex('31 c0 c3'))             # false

    # Reuse the original Use-slot submission with a 12-byte interaction.
    # Non-crates keep the stock range test and ten-entry switch. Both crate
    # exits preserve child traversal. Never send a crate to unit seat search.
    start = build.dispatch
    default = start + 0x244
    code = bytearray.fromhex('74 0b')                  # skip range for non-0x184 types
    _branch(code, start, 'e8', build.padding)
    _branch(code, start, '0f 82', start + 0x334)       # original too-far exit
    code.extend(bytes.fromhex('41 83 ff 0b 75 3b'))    # R15D != 11 -> original switch
    _branch(code, start, 'e8', check)
    code.extend(bytes.fromhex('84 c0'))
    _branch(code, start, '0f 84', default)
    code.extend(bytes.fromhex('48 8b 44 24 60 8b 48 2c 8b d3'))
    _branch(code, start, 'e8', build.visible)          # native item visibility test
    code.extend(bytes.fromhex('84 c0'))
    _branch(code, start, '0f 84', default)
    code.extend(bytes.fromhex('c6 44 24 40 01'))       # process children
    code.extend(bytes.fromhex('48 c7 44 24 68 01 00 00 00 89 5c 24 70'))  # type 1, EBX
    _branch(code, start, 'e9', start + 0x174)          # consumer mask 1
    # Pickup clears the weapon slot. The next control update normally picks
    # another weapon, overwriting grab_object before the throw can play.
    # R13 points to the controlled unit. Only a biped carrying a crate should
    # keep NONE. Tail-call the original selector for all other units.
    select = build.padding + len(helpers) + len(guard)
    carry = bytearray.fromhex(
        '41 80 bd b2 00 00 00 00 75 0e '  # not a biped
        '41 83 bd 98 12 00 00 ff 74 04 '  # no held crate
        '83 c8 ff c3')                     # return NONE
    _branch(carry, select, 'e9', build.select_weapon)
    original, redirect = bytearray(), bytearray()
    _branch(original, build.auto_select, 'e8', build.select_weapon)
    _branch(redirect, build.auto_select, 'e8', select)

    # The two short skips above and the checked padding rely on these sizes.
    if len(code) != len(_DISPATCH) or len(helpers) + len(guard) + len(carry) != 223:
        raise ValueError('Unexpected player grab code layout')
    return helpers + guard + carry, bytes(code), bytes(redirect), bytes(original)


def patch_records(path, game, tool, *, data=None):
    """Return verified (file offset, replacement, original) memory patches."""
    if game not in {'halo4', 'halo2a'} or tool not in {'sapien', 'tag_test'}:
        return []
    if data is None:
        data = Path(path).read_bytes()
    build = _PROFILES.get(hashlib.sha256(data).hexdigest())
    if build is None or (build.game, build.tool) != (game, tool):
        return []

    helpers, dispatch, redirect, original_call = _crate_code(build)
    # The old crate prompt passes the local user index (R15D or R12D).
    # Like the other prompts, the HUD needs the full player datum in ESI.
    prompt = bytes.fromhex('41 8b cf' if game == 'halo4' else '41 8b cc')
    records = []
    for rva, replacement, original in (
        (build.padding, helpers, bytes(len(helpers))),
        (build.crate_prompt, bytes.fromhex('8b ce 90'), prompt),
        (build.auto_select, redirect, original_call),
        (build.dispatch, dispatch, _DISPATCH),
        (build.seat, _SELECT_SEAT, _SEAT),
    ):
        offset = rva - _TEXT_BIAS
        if len(original) != len(replacement) or data[offset:offset + len(original)] != original:
            raise ValueError(f'Player grab patch mismatch in {Path(path).name} at 0x{offset:X}')
        records.append((offset, replacement, original))
    return records
