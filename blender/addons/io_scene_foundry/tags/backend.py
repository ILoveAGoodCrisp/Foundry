"""Typed blam-tags lifecycle without Blender or ManagedBlam dependencies."""
from __future__ import annotations

from collections.abc import Iterable, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
import importlib
import json
from os import PathLike
from dataclasses import dataclass
from functools import lru_cache
from types import TracebackType
from typing import TYPE_CHECKING, Protocol, Self, cast, runtime_checkable
import zlib
import warnings

if TYPE_CHECKING:
    import blam_tags


class BlamTagsModule(Protocol):
    """Runtime module surface used by the backend's lazy wheel import."""

    TagFile: type[blam_tags.TagFile]
    TagReadError: type[Exception]

    def format_group_tag(self, tag: int) -> str: ...

    def parse_group_tag(self, value: str) -> int | None: ...


@runtime_checkable
class RelativeTagPath(Protocol):
    """Path surface shared by native references and remaining legacy callers."""

    @property
    def RelativePathWithExtension(self) -> str: ...


class ArrayValue(Protocol):
    """Native blam-tags numeric value that exposes its components."""

    def to_array(self) -> Sequence[float]: ...


TagPathInput = str | PathLike[str] | RelativeTagPath
ControlPoint = tuple[tuple[float, float, float], tuple[float, float, float, float]]
LEGACY_IMPORT_INFO_SUFFIXES = frozenset({
    '.ass', '.jms', '.jmm', '.jma', '.jmt', '.jmz', '.jmv', '.jmw', '.jmo',
    '.jmr', '.jmrx',
})
IMPORT_INFO_SUFFIXES = LEGACY_IMPORT_INFO_SUFFIXES | {'.gr2'}

PROFILES: dict[str, str] = {
    'halo1': 'haloce_mcc', 'halo2': 'halo2_mcc', 'halo3': 'halo3_mcc',
    'halo3odst': 'halo3odst_mcc', 'reach': 'haloreach_mcc',
    'halo4': 'halo4_mcc', 'halo2a': 'halo2amp_mcc',
}


@dataclass(frozen=True)
class TagReference:
    """Project-bound reference. Names match existing Foundry consumers during migration."""
    root: Path
    RelativePath: str
    Extension: str

    @property
    def RelativePathWithExtension(self) -> str:
        return f'{self.RelativePath}.{self.Extension}'

    @property
    def Filename(self) -> str:
        return str(self.root / self.RelativePathWithExtension)

    @property
    def ShortName(self) -> str:
        return Path(self.RelativePath).name

    @property
    def ShortNameWithExtension(self) -> str:
        return f'{self.ShortName}.{self.Extension}'

    def ToString(self) -> str:
        return self.RelativePathWithExtension

    def IsTagFileAccessible(self) -> bool:
        return Path(self.Filename).is_file()


@dataclass(frozen=True)
class ImportInfoSource:
    """One source file retained in a tag's import-information metadata."""

    path: str
    size: int
    compressed_data: bytes

    @property
    def suffix(self) -> str:
        return Path(self.path.replace('\\', '/')).suffix.lower()

    def decompressed_data(self) -> bytes:
        data = zlib.decompress(self.compressed_data)
        if len(data) != self.size:
            raise ValueError(
                f'{self.path}: import-info size is {self.size}, decompressed to {len(data)} bytes')
        return data


@lru_cache(maxsize=32)
def group_names(metadata_path: str | PathLike[str]) -> dict[str, str]:
    names = cast(dict[str, str],
                 json.loads(Path(metadata_path).read_text(encoding='utf-8'))['tag_index'])
    # blam-tags formats integer group codes without their trailing space padding.
    return {group.rstrip(): extension for group, extension in names.items()}


_read_only_tags = ContextVar('foundry_read_only_tags', default=False)


@contextmanager
def read_only_tags():
    """Prevent tag saves throughout a read operation, including nested tags."""
    token = _read_only_tags.set(True)
    try:
        yield
    finally:
        _read_only_tags.reset(token)


class TagDocument:
    """Explicit change tracking; failed operations never implicitly save."""

    def __init__(self, path: TagPathInput, *, tags_root: str | PathLike[str], game: str,
                 extension: str | None = None, must_exist: bool = False,
                 always_save: bool = False,
                 allow_linked_read: bool = False,
                 definitions: str | PathLike[str] | None = None) -> None:
        self.valid: bool = False
        self._tag: blam_tags.TagFile | None = None
        self.tag_has_changes: bool = False
        self.always_save: bool = always_save
        self.read_only: bool = _read_only_tags.get()
        self.allow_linked_read = allow_linked_read and self.read_only
        if game not in PROFILES:
            raise ValueError(f'Unsupported Foundry game: {game!r}')
        self.game: str = game
        self.definitions: Path = Path(definitions) if definitions is not None else Path(__file__).parent / 'definitions'
        self.definitions_profile: str = PROFILES[game]
        self.tags_root: Path = Path(tags_root).resolve()
        if isinstance(path, RelativeTagPath):
            path = path.RelativePathWithExtension
        path = Path(path)
        if extension:
            path = path.with_suffix('.' + extension)
        project_path = self.tags_root / path
        self.system_path: Path = project_path.resolve()
        try:
            self.path: str = str(self.system_path.relative_to(self.tags_root))
        except ValueError as exc:
            # A project can link to a shared tag library. Keep its lexical
            # reference when inspecting it and resolve further refs in this project.
            if (not self.allow_linked_read or '..' in project_path.parts
                    or not project_path.is_relative_to(self.tags_root)):
                raise ValueError(f'Tag must be inside {self.tags_root}: {path}') from exc
            self.path = str(project_path.relative_to(self.tags_root))
        try:
            self.api: BlamTagsModule = cast(
                BlamTagsModule, importlib.import_module('blam_tags'))
        except ImportError as exc:
            raise RuntimeError('blam-tags is unavailable. Install Foundry with its blam-tags wheel.') from exc
        self.tag_is_new: bool = not self.system_path.exists()
        schema = self.definitions / self.definitions_profile / (self.system_path.suffix[1:] + '.json')
        if self.tag_is_new:
            if must_exist or self.read_only:
                raise FileNotFoundError(self.system_path)
            if not schema.is_file():
                raise FileNotFoundError(f'Missing blam-tags schema: {schema}')
            if game in {'halo1', 'halo2'}:
                self._tag = self.api.TagFile.new_classic(schema, game)
                self.tag_has_changes = True
                self.valid = True
                return
            self._tag = self.api.TagFile.new(schema)
            self.tag_has_changes = True
        else:
            try:
                if game in {'halo1', 'halo2'}:
                    if not schema.is_file():
                        raise FileNotFoundError(f'Missing blam-tags schema: {schema}')
                    self._tag = self.api.TagFile.read_classic(self.system_path, schema)
                else:
                    from .scenario_save_history import current, read_bytes
                    scope = current()
                    self._tag = (self.api.TagFile.read_from_bytes(read_bytes(self.system_path))
                                 if scope and self.system_path in scope.reads else self.api.TagFile.read(self.system_path))
            except self.api.TagReadError as exc:
                exc.add_note(f'Failed to read tag: {self.system_path}')
                raise
        self.valid = True

    @property
    def tag(self) -> blam_tags.TagFile:
        """Return the open wheel handle, preserving its concrete type for callers."""
        if self._tag is None:
            raise RuntimeError('Tag document is closed')
        return self._tag

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type: type[BaseException] | None,
                 exc_value: BaseException | None,
                 traceback: TracebackType | None) -> None:
        try:
            if (exc_type is None and self.valid and not self.read_only
                    and not _read_only_tags.get() and (self.tag_has_changes or self.always_save)):
                self.save()
        finally:
            self._tag = None
            self.valid = False

    def save(self) -> None:
        if self.read_only or _read_only_tags.get():
            raise RuntimeError('Cannot save tags during a read-only operation')
        if not self.valid:
            raise RuntimeError('Cannot save a closed tag')
        resources = (self.tag.root().field('scenario resources')
                     if self.system_path.suffix.lower() == '.scenario' else None)
        if resources is not None and len(resources.as_block()):
            from .scenario_resources import save_scenario
            save_scenario(self)
        else:
            self.system_path.parent.mkdir(parents=True, exist_ok=True)
            self.tag.write_atomic(self.system_path)
        self.tag_has_changes = False

    def required_field(self, struct: blam_tags.TagStruct, name: str) -> blam_tags.TagField:
        field = struct.field(name)
        if field is None:
            raise ValueError(f'{self.path}: missing field {name!r} in {struct.path!r}')
        return field

    def value(self, struct: blam_tags.TagStruct, name: str) -> object:
        return self.required_field(struct, name).value

    def optional_flag(self, struct: blam_tags.TagStruct, name: str, flag: str) -> bool:
        """Treat feature flags absent from an older stored layout as disabled."""
        field = struct.field(name)
        if field is None:
            return False
        options = field.options()
        if options is None or not options.is_flags:
            raise TypeError(f'{self.path}: {name!r} is not flags')
        try:
            return bool(field.get_flag(flag))
        except KeyError:
            return False

    def block(self, struct: blam_tags.TagStruct, name: str) -> blam_tags.TagBlock:
        block = self.required_field(struct, name).as_block()
        if block is None:
            raise TypeError(f'{self.path}: {name!r} is not a block')
        return block

    def reference(self, struct: blam_tags.TagStruct, name: str, *,
                  skip_unsupported: bool = False) -> TagReference | None:
        value = self.value(struct, name)
        if value is None:
            return None
        group, path = cast(tuple[int, str], value)
        if not path:
            return None
        group = self.api.format_group_tag(group)
        extension = group_names(str(self.definitions / PROFILES[self.game] / '_meta.json')).get(group)
        if extension is None:
            if skip_unsupported:
                warnings.warn(f'{self.path}: skipping unsupported {name!r} reference '
                              f'{path!r} (tag group {group!r})', stacklevel=2)
                return None
            raise ValueError(f'{self.path}: unknown tag group {group!r}')
        return TagReference(self.tags_root, path.replace('/', '\\'), extension)

    def reference_from_path(self, path: str | PathLike[str]) -> TagReference:
        path = (self.tags_root / Path(path)).resolve().relative_to(self.tags_root)
        if not path.suffix:
            raise ValueError(f'Tag reference needs an extension: {path}')
        return TagReference(self.tags_root, str(path.with_suffix('')), path.suffix[1:])

    def set_reference(self, struct: blam_tags.TagStruct, name: str,
                      path: TagPathInput | None) -> None:
        value: tuple[int, str] | None = None
        if path is not None:
            if isinstance(path, RelativeTagPath):
                path = path.RelativePathWithExtension
            reference = self.reference_from_path(path)
            names = group_names(str(self.definitions / PROFILES[self.game] / '_meta.json'))
            groups = [group for group, extension in names.items() if extension == reference.Extension]
            if len(groups) != 1:
                raise ValueError(f'Unknown or ambiguous tag extension: {reference.Extension}')
            group = self.api.parse_group_tag(groups[0])
            if group is None:
                raise ValueError(f'Invalid tag group: {groups[0]!r}')
            value = group, reference.RelativePath
        field = self.required_field(struct, name)
        if field.value != value:
            field.set(value)
            self.tag_has_changes = True

    def import_info_sources(self) -> list[ImportInfoSource]:
        """Return supported source payloads from modern or classic import info.

        Modern tags store import information as a separate top-level struct. Halo 2
        stores the same records in an ``import info`` block on the tag root.
        """
        info_structs: list[blam_tags.TagStruct] = []
        attached = self.tag.import_info()
        if attached is not None:
            info_structs.append(attached)
        else:
            embedded = self.tag.root().field('import info')
            if embedded is not None:
                block = embedded.as_block()
                if block is not None:
                    info_structs.extend(block[index] for index in range(len(block)))
                else:
                    struct = embedded.as_struct()
                    if struct is not None:
                        info_structs.append(struct)

        sources: list[ImportInfoSource] = []
        for info in info_structs:
            files_field = info.field('files')
            files = None if files_field is None else files_field.as_block()
            if files is None:
                continue
            for element in files:
                path_field = element.field('path')
                data_field = element.field('zipped data')
                size_field = element.field('size')
                if path_field is None or data_field is None or size_field is None:
                    continue
                path = str(path_field.value or '').strip()
                suffix = Path(path.replace('\\', '/')).suffix.lower()
                if not path or suffix not in IMPORT_INFO_SUFFIXES:
                    continue
                compressed_data = data_field.as_data()
                if not compressed_data:
                    continue
                size = int(size_field.value)
                if size < 0:
                    continue
                sources.append(ImportInfoSource(path, size, compressed_data))
        return sources

    @staticmethod
    def path_exists(path: TagReference | None) -> bool:
        return path is not None and Path(path.Filename).is_file()


class ReferenceField:
    """Small compatibility boundary for callers using model.reference_*.Path."""
    def __init__(self, document: TagDocument, name: str) -> None:
        self.document, self.name = document, name

    @property
    def Path(self) -> TagReference | None:
        return self.document.reference(self.document.tag.root(), self.name)

    @Path.setter
    def Path(self, value: TagPathInput | None) -> None:
        self.document.set_reference(self.document.tag.root(), self.name, value)


class CameraTrackDocument(TagDocument):
    """Control points are (position xyz, quaternion ijkw) pairs."""

    def __init__(self, path: TagPathInput, *, tags_root: str | PathLike[str],
                 game: str, must_exist: bool = False, always_save: bool = False,
                 definitions: str | PathLike[str] | None = None) -> None:
        super().__init__(path, tags_root=tags_root, game=game,
                         extension='camera_track', must_exist=must_exist,
                         always_save=always_save, definitions=definitions)

    def control_points(self) -> list[ControlPoint]:
        block = self.block(self.tag.root(), 'control points')
        points: list[ControlPoint] = []
        for index in range(len(block)):
            element = block[index]
            position = cast(ArrayValue, self.required_field(element, 'position').value)
            orientation = cast(ArrayValue, self.required_field(element, 'orientation').value)
            points.append((tuple(position.to_array()), tuple(orientation.to_array())))
        return points

    def replace_control_points(self, points: Iterable[ControlPoint]) -> None:
        points = list(points)
        if not 1 <= len(points) <= 16:
            raise ValueError('Camera tracks require between 1 and 16 control points')
        if any(len(p) != 3 or len(q) != 4 for p, q in points):
            raise ValueError('Expected position xyz and quaternion ijkw')
        block = self.block(self.tag.root(), 'control points')
        block.clear()
        for position, orientation in points:
            # Adding invalidates element handles; fetch after each addition.
            element = block[block.add()]
            for name, value in (('position', position), ('orientation', orientation)):
                field = self.required_field(element, name)
                field.set(type(field.value)(*value))
        self.tag_has_changes = True
