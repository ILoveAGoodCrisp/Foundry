"""Collect native Reach syntax files without using Sapien's Save As dialog."""
from concurrent.futures import CancelledError
import ctypes as C
from pathlib import Path
import struct
from tempfile import TemporaryDirectory
import time

from . import sapien_editor, sapien_name_export_native as command
from .sapien_live_scripts import CompiledMemory


FORMATS = {
    'PREDITOR': (1, 'hsc_scenario.syninc', b'keyword script global'),
    'ULTRAEDIT': (2, 'hsc_syntax.uew', b'/L1"HaloScript"'),
}


def available(session):
    process = getattr(session, 'process', None)
    return (getattr(session, 'live_view', False) and sapien_editor.supported(session)
            and bool(getattr(process, 'sapien_name_export_request', 0)))


def export(session, format, cancelled, deadline):
    """Run on the session worker. Only the private copy is visible to Sapien."""
    if not available(session):
        raise ValueError('Open a supported Sapien Live View to export script names')
    action, filename, signature = FORMATS[format]
    memory = CompiledMemory(session)
    process = memory.process
    request = process.sapien_name_export_request
    if retired := getattr(process, 'sapien_name_export_retired', None):
        if not struct.unpack('<I', process.read(request + 4, 4))[0]:
            raise TimeoutError('The previous native export is still unacknowledged. Reopen Live View before retrying.')
        retired.cleanup()
        process.sapien_name_export_retired = None
    if cancelled.is_set():
        raise CancelledError('Script name export cancelled')
    user, window = memory.private_window(deadline)
    directory = TemporaryDirectory(prefix='foundry_hs_names_')
    preserve = False
    try:
        target = Path(directory.name).resolve() / filename
        try:
            encoded = str(target).encode('mbcs') + b'\0'
        except UnicodeError as exc:
            raise ValueError('Sapien cannot represent the temporary directory in its Windows code page') from exc
        if len(encoded) > command.CAPACITY:
            raise ValueError('The Windows temporary directory is too long for Sapien’s exporter')
        if cancelled.is_set():
            raise CancelledError('Script name export cancelled')
        memory.check()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError('Script name export expired before reaching Sapien')
        result = C.c_size_t()
        process.write(request, struct.pack('<IIQII', action, 0, memory.root, 0, len(encoded)) + encoded)
        if not user.SendMessageTimeoutW(window, command.MESSAGE, 0, 0, 2, max(1, int(remaining * 1000)), C.byref(result)):
            # A timeout does not prove the UI message will never run. Retain
            # its owned path until the editor acknowledges the writer.
            process.sapien_name_export_retired = directory
            preserve = True
            raise TimeoutError('Sapien did not acknowledge the script name export')
        status, = struct.unpack('<I', process.read(request + 4, 4))
        if status == 2:
            raise ValueError('The Sapien scenario changed during script name export')
        if status != 1 or result.value != status:
            raise RuntimeError('Sapien did not complete the script name export')
        memory.check()
        if cancelled.is_set():
            raise CancelledError('Script name export cancelled')
        if not target.is_file() or target.stat().st_size > 8 * 1024 * 1024:
            raise ValueError('Sapien did not generate a valid script-name file')
        data = target.read_bytes()
        if not data.startswith(signature) or not data.endswith(b'\n'):
            raise ValueError('Sapien returned an invalid script-name file')
        return data
    finally:
        if not preserve:
            directory.cleanup()
