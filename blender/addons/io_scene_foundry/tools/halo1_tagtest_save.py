"""Prepare a fresh campaign save for a Halo 1 Tag Test launch."""

from contextlib import contextmanager
import ctypes
from pathlib import Path


def _save_root():
    documents = ctypes.create_unicode_buffer(260)
    # The game uses the Windows Documents folder, which can be redirected.
    if ctypes.windll.shell32.SHGetFolderPathW(None, 5, None, 0, documents) != 0:
        raise OSError('Could not locate the Windows Documents folder for the Halo 1 save')
    return Path(documents.value, 'My Games', 'Halo1A')


def _active_save(root):
    profiles = (root / 'savegames').resolve()
    try:
        # The first field is a NUL-terminated path in the Windows ANSI code page.
        profile_path = (root / 'lastprof.txt').read_bytes().split(b'\0', 1)[0]
    except FileNotFoundError:
        profile_path = b''
    try:
        profile = Path(profile_path.decode('mbcs')) if profile_path else profiles / 'New001'
        if not profile.is_absolute() or profile.resolve().parent != profiles:
            raise ValueError('Unexpected Halo 1 profile path')
    except ValueError as error:
        raise ValueError('Could not identify the Halo 1 profile selected in lastprof.txt') from error
    return profile / 'savegame.bin'


@contextmanager
def fresh_save():
    """Move the active save aside and put it back if the tool fails to launch."""
    save = _active_save(_save_root())
    backup = save.with_suffix('.foundry.bak')
    try:
        save.replace(backup)
    except FileNotFoundError:
        yield None
        return
    except PermissionError as error:
        raise OSError(f'Could not back up {save}. Close Halo 1 Tag Test and try again') from error

    try:
        yield backup
    except BaseException:
        if not save.exists():
            try:
                backup.rename(save)
            except OSError as error:
                print(f'Warning: Could not restore the Halo 1 save from {backup}: {error}')
        raise
