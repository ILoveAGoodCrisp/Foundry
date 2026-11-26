"""Optional, process-only background-running patches for editing kit launches."""
import hashlib
from pathlib import Path

from .game_patch_data import BACKGROUND_ADDITIONAL_SITES, BACKGROUND_PROFILES
from .halo1_remote_patch import SHA256 as HALO1_TAGTEST_SHA256


_HALO2_WINDOW_SITES = {
    # H2EK and H2EKHalo, respectively.
    'd0b71186d3948c48ddd02e2ccb88fa13e77e25a3d8f7fa60922f23a2a0073e36': (0x51134C, 0x50B9A3),
    'c29f416780aec399c2412f708c32ccc10e6d6dae90a39400702e9ed9830ce35a': (0x5C45FC, 0x5BE4F2),
}


def keep_tagtest_window_hidden(process):
    """Suppress classic TagTest window activation in hidden previews."""
    digest = process.image.build.sha256
    if digest == HALO1_TAGTEST_SHA256:
        base = process.base
        # Store the HWND as usual, then skip SetForegroundWindow,
        # SetActiveWindow, SetFocus and ShowWindow. Drop the first HWND push.
        process.patch(base + 0x43E830, b'\x56', b'\x90')
        process.patch(base + 0x43E83D, b'\xff\x15', b'\xeb\x1b')
        # Changing resolution also shows and focuses the window. Keep the resize.
        process.patch(base + 0x43EB79, b'\x6a\x05', b'\xeb\x0e')
        # Skip the window minimise/restore call on pause-state transitions.
        process.patch(base + 0x47631A, b'\xe8\xd1\x2a\x00\x00', b'\x90' * 5)
        return

    sites = _HALO2_WINDOW_SITES.get(digest)
    if sites is None:
        return
    main, auxiliary = sites
    # The main window is created hidden. Skip its ShowWindow,
    # SetForegroundWindow and SetFocus calls after successful creation.
    process.patch(process.base + main, b'\xff\x35', b'\xeb\x23')
    # The full-screen path can position a separate window. Replace
    # SWP_SHOWWINDOW with SWP_NOACTIVATE and SW_RESTORE with SW_HIDE.
    for site in (auxiliary, auxiliary + 0x28):
        process.patch(process.base + site, b'\x6a\x40', b'\x6a\x10')
    process.patch(process.base + auxiliary + 0x1F, b'\x6a\x09', b'\x6a\x00')


def background_patch_records(path, game, tool, *, data=None):
    """Validate the selected executable before returning any memory writes.

    These records bypass the native focus-loss pause transition and let H1's
    DirectSound buffers play in the background. Input focus, explicit pause
    commands and editor dialogs keep their normal rules.
    No script is sent and nothing is written to the executable on disk.
    """
    if tool not in {'sapien', 'sapien_play', 'tag_test', 'tag_play'}:
        raise ValueError('Run in Background applies only to Sapien and tag test')
    # These editors already run in the background; no patch is necessary.
    if game in {'halo4', 'halo2a'} and tool in {'sapien', 'sapien_play'}:
        return []
    if data is None:
        data = Path(path).read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    if game == 'reach' and digest not in BACKGROUND_PROFILES:
        # Preserve support for explicitly inspected Reach variants and loop_it
        # edits. No other file modifications are accepted or normalized.
        from .reach_runtime_patches import identify_build
        digest = identify_build(data).sha256
    profile = BACKGROUND_PROFILES.get(digest)
    if profile is None or profile[:2] != (game, tool):
        raise ValueError(
            f'Run in Background has no verified patch for {Path(path).name} '
            f'({game}, {tool}). Turn off Run in Background to use the original behaviour')
    _, _, offset, original, replacement = profile
    if not original:
        return []
    sites = ((offset, original, replacement), *BACKGROUND_ADDITIONAL_SITES.get(digest, ()))
    records = []
    for offset, original, replacement in sites:
        original, replacement = bytes.fromhex(original), bytes.fromhex(replacement)
        if len(original) != len(replacement) or data[offset:offset + len(original)] != original:
            raise ValueError(f'Run in Background instruction mismatch in {Path(path).name}')
        records.append((offset, replacement, original))
    return records
