"""Validate legacy JMI inputs and Halo 2 compiled bulk-model geometry."""
from io import StringIO
from pathlib import Path

from .jms_format import JMS, JMSError, Reader
from ..exceptions import ExportCancelled
from ..tags.backend import TagDocument


def validate_sources(path, *, expected_version=None):
    """Return child names with geometry, before any output tag is touched."""
    path = Path(path)
    try:
        data = path.read_bytes()
        encoding = 'utf-16' if data[:2] in (b'\xff\xfe', b'\xfe\xff') else 'utf-8-sig'
        try:
            text = data.decode(encoding)
        except UnicodeDecodeError:
            text = data.decode('cp1252')
        reader = Reader(StringIO(text))
        version = reader.integer()
        if not 8207 <= version <= 8213:
            raise JMSError(f'Unsupported JMI version: {version}')
        if expected_version is not None and version != expected_version:
            raise JMSError(f'Expected JMI version {expected_version}, got {version}; export geometry again')
        count = reader.integer()
        if not 1 <= count <= 65535:
            raise JMSError(f'Invalid JMI child count: {count}')
        children = [reader.text() for _ in range(count)]
        try:
            extra = reader.text()
        except JMSError:
            pass
        else:
            raise JMSError(f'Unexpected trailing JMI data: {extra!r}')
        seen = set()
        for child in children:
            if (not child or child in {'.', '..'} or child.endswith((' ', '.'))
                    or any(c in '<>:"/\\|?*' or ord(c) < 32 for c in child)):
                raise JMSError(f'Invalid JMI child name: {child!r}')
            if child.casefold() in seen:
                raise JMSError(f'Duplicate JMI child: {child!r}')
            seen.add(child.casefold())
            source = path.parent / child / 'render' / (child + '.jms')
            if not source.is_file():
                raise JMSError(f'Missing JMI render source: {source}')
            # Tool reads the render directory, including any additional JMS
            # sources left there during a Tags Only export.
            has_geometry = False
            for model_path in sorted(source.parent.glob('*.jms')):
                try:
                    model = JMS.from_file(model_path)
                    if expected_version is not None and model.version != version:
                        raise JMSError(f'Expected JMS version {version}, got {model.version}')
                except (OSError, ValueError) as error:
                    raise JMSError(f'Invalid JMI render source {model_path}: {error}') from error
                has_geometry |= bool(model.vertices and model.triangles)
            if not has_geometry:
                raise JMSError(f'JMI child {child!r} has no render triangles')
        return tuple(children)
    except (OSError, ValueError) as error:
        raise ExportCancelled(f'Cannot import {path.name}: {error}') from error


def validate_output(path, tags_root, children):
    """Reject missing children and empty/invalid geometry even after exit zero."""
    try:
        with TagDocument(path, tags_root=tags_root, game='halo2', must_exist=True) as tag:
            root = tag.tag.root()
            models = tag.block(root, 'models')
            vertices = tag.block(root, 'raw vertices')
            indices = tag.block(root, 'indices')
            names = {str(tag.value(row, 'model name')).casefold(): row for row in models}
            for child in children:
                model = names.get(child.casefold())
                if model is None:
                    raise ValueError(f'missing compiled model {child!r}')
                start = int(tag.value(model, 'index start'))
                count = int(tag.value(model, 'index count'))
                if not vertices or count < 3 or count % 3 or start < 0 or start + count > len(indices):
                    raise ValueError(f'empty or incomplete compiled model {child!r}')
                if any(not 0 <= int(tag.value(indices[i], 'index')) < len(vertices)
                       for i in range(start, start + count)):
                    raise ValueError(f'invalid compiled vertex index in {child!r}')
    except (OSError, ValueError, RuntimeError) as error:
        raise ExportCancelled(f'Tool did not produce the requested JMI geometry: {error}') from error
