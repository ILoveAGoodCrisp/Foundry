"""Optional, process-only background-running patches for editing kit launches."""
import hashlib
from pathlib import Path

from .game_patch_data import BACKGROUND_ADDITIONAL_SITES, BACKGROUND_PROFILES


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
