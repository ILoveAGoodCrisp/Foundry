"""Restore native Windows sizing for the verified Halo 1 Tag Test build."""
import hashlib
from pathlib import Path

from .halo1_remote_patch import SHA256


# Keep the existing window styles and renderer's WM_SIZE handling.
# File offsets with original and replacement branch instructions.
_RESIZE_SITES = (
    (0x477A62, b'\x75\x22', b'\x75\x3c'),  # WM_SETCURSOR: defer non-client hits to Windows.
    (0x477CBD, b'\x74\x25', b'\x74\x0e'),  # WM_SYSCOMMAND: pass SC_MAXIMIZE through.
    (0x477CC6, b'\x74\x1c', b'\x74\x05'),  # WM_SYSCOMMAND: pass SC_SIZE through.
)


def resize_patch_records(path):
    """Return process-only patches, or use native behaviour on other builds."""
    data = Path(path).read_bytes()
    if hashlib.sha256(data).hexdigest() != SHA256:
        return []
    if any(data[offset:offset + len(original)] != original
           for offset, original, _ in _RESIZE_SITES):
        raise ValueError(f'Halo 1 window sizing instruction mismatch in {Path(path).name}')
    return [(offset, replacement, original) for offset, original, replacement in _RESIZE_SITES]
