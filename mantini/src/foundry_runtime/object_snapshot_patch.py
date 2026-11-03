"""Build-checked object_snapshot file-output fixes, applied only in memory."""
import hashlib
from pathlib import Path


# (game, tool, (file offset, native context) pairs). Context includes both
# calls surrounding the bool argument, not just the three changed bytes.
PROFILES = {
    # reach_sapien.exe
    'c3c9521c7f5ee6669807072e97f5298a26b84de84153c11605baff9958fc1718': ('reach', 'sapien', (
        (0xBC7868, 'e8d39f60ff458bc0488d9530010100488d4df0e8809496ff'),  # .osk
        (0xBC8192, 'e8a99660ff458bc0488d95c0000100488d4d80e8568b96ff'),  # .oss
    )),
    # reach_tag_test.exe
    'cbdd8448a87a433b0dffc0de47d06db7a18b4bf868b96b057135daa86790aba8': ('reach', 'tag_test', (
        (0x86F148, 'e813dd7eff4533c0488d9530010100488d4df0e800c786ff'),  # .osk
        (0x86FA72, 'e8e9d37eff4533c0488d95c0000100488d4d80e8d6bd86ff'),  # .oss
    )),
    # reach_tag_test_telnet.exe
    '864d71309736b9e60c065178dcf3f65a3911e313b3990778ae2a89cddbb3b57d': ('reach', 'tag_test', (
        (0x842A48, 'e8435981ff4533c0488d9530010100488d4df0e8303b89ff'),  # .osk
        (0x843372, 'e8195081ff4533c0488d95c0000100488d4d80e8063289ff'),  # .oss
    )),
    # halo4_tag_test.exe
    'b7468db9fd160b035c329540ee0b0d47bcf609e1ba6e85ae4f204b70661113a6': ('halo4', 'tag_test', (
        (0x91111A, 'e8511b76ff4533c0488d9580010100488d4d40e83eea7cff'),  # .osk
        (0x911C12, 'e8591076ff4533c0488d95c0000100488d4d80e846df7cff'),  # .oss
    )),
    # sapien.exe
    '21f1d17be5a50ed8c3b3ad4cca8bf549efc59531a8c5083a48047e503deb49ce': ('halo4', 'sapien', (
        (0xC9F22A, 'e8618757ff4533c0488d9580010100488d4d40e8fe2591ff'),  # .osk
        (0xC9FD22, 'e8697c57ff4533c0488d95c0000100488d4d80e8061b91ff'),  # .oss
    )),
}


def patch_records(path, game, tool, *, data=None):
    """Return (offset, replacement, original) records for inspected standard tools.

    Unknown images get no writes. Reach play lacks the implementation; 2AMP's
    helper has different argument semantics and must not receive this patch.
    """
    if game not in {'reach', 'halo4'} or tool not in {'tag_test', 'sapien'}:
        return []
    if data is None:
        data = Path(path).read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    if game == 'reach' and digest not in PROFILES:
        from foundry_runtime.reach_runtime_patches import identify_build
        try:
            digest = identify_build(data).sha256
        except ValueError:
            return []
    profile = PROFILES.get(digest)
    if profile is None or profile[:2] != (game, tool):
        return []
    records = []
    for offset, context in profile[2]:
        expected = bytes.fromhex(context)
        current = data[offset:offset + len(expected)]
        # Our historical Reach Sapien reference already had the supplied fix.
        # identify_build also accepts its byte-for-byte inspected Steam original.
        if expected[5:8] == b'\x45\x8b\xc0' and current[5:8] == b'\x45\x33\xc0':
            expected = expected[:5] + current[5:8] + expected[8:]
        if current != expected:
            raise ValueError(f'object_snapshot instruction mismatch in {Path(path).name}')
        # bool use_reports_directory=true. Only R8B is consumed by this helper;
        # never rely on the printf call leaving a useful value in volatile R8.
        replacement = expected[:5] + b'\x41\xb0\x01' + expected[8:]
        records.append((offset, replacement, expected))
    return records
