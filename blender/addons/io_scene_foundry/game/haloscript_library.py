"""Plain-text storage for reusable custom HaloScript commands."""
from pathlib import Path
import tempfile


def directory(project):
    if not project:
        raise ValueError('Select a Halo project first')
    return Path(project).resolve() / 'bin' / 'haloscript'


def export_path(path):
    if not str(path).strip():
        raise ValueError('Choose a file to save')
    return Path(path).with_suffix('.hsc')


def read(path):
    path = Path(path)
    if path.suffix.lower() not in {'.hsc', '.txt'}:
        raise ValueError('Choose a HaloScript (.hsc) or text (.txt) file')
    data = path.read_bytes()
    # Accept Notepad's UTF-16 and UTF-8 BOMs, as well as ordinary UTF-8/ASCII.
    encoding = 'utf-16' if data.startswith((b'\xff\xfe', b'\xfe\xff')) else 'utf-8-sig'
    try:
        text = data.decode(encoding)
    except UnicodeError as exc:
        raise ValueError('Save the script as UTF-8 or UTF-16 text before importing') from exc
    if '\0' in text:
        raise ValueError('The selected file contains NUL characters; choose a text file')
    return text


def save(path, text):
    path = export_path(path)
    if '\0' in text:
        raise ValueError('HaloScript files cannot contain NUL characters')
    path.parent.mkdir(parents=True, exist_ok=True)
    # Replace only after the complete export has been written successfully.
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', newline='',
                dir=path.parent, prefix='.haloscript_', suffix='.tmp', delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(text)
        temporary.replace(path)
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()
    return path
