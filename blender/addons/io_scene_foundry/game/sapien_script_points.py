"""Guarded spatial and structural updates to Reach command-script points."""
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
import struct

from .sapien_authoring import Memory
from .sapien_objective_tree import PendingEdit
from .sapien_navigation import floor_sector
from .sapien_reference_frames import FramePublication, read_table
from . import sapien_sync_native as native
from ..tags import scenario_script_points as tags
from ..tags.backend import read_only_tags
from ..tags.scenario import ScenarioDocument
from ..tags.scenario_floor_points import SurfaceLookup


def pose(raw):
    return tags.Pose(struct.unpack_from('<3f', raw, 36), struct.unpack_from('<2f', raw, 56),
                     struct.unpack_from('<h', raw, 50)[0])


def identity(catalog):
    return tuple((k, p.set_name, p.name, p.restriction, p.reference) for k, p in catalog.points.items())


def frame_slot(index, slots):
    return slots[index] if 0 <= index < len(slots) else index


class ScriptPoints(Memory):
    def __init__(self, session, root, source):
        super().__init__(session)
        self.root_path, self.source = Path(root), source
        with read_only_tags():
            self.document = ScenarioDocument(self.root_path/source, tags_root=self.root_path, game='reach', must_exist=True)
        baseline = tags.catalog(self.document)
        key = baseline.revision, baseline.frames
        self.documents = {key: self.document.tag.write_to_bytes()}
        self.frame_baselines = {key: baseline}
        if baseline.restriction:
            raise PendingEdit(baseline.restriction)
        self.capture(baseline)
        self.original = self.current_catalog = baseline
        self.baselines = {baseline.revision: baseline}
        self.accepted = None

    def capture(self, baseline):
        table = FramePublication(self, baseline.frames)
        frame_slots = table.slots
        groups, guards = self.block(self.root+0x460, 132, 1)
        self.addresses, self.raw = {}, {}
        if groups:
            sets, more = self.block(groups[0], 56, 200); guards.extend(more)
            if len(sets) != len(baseline.sets):
                raise PendingEdit('Loaded script point sets differ from the saved tag. Reload Live View.')
            for si, address in enumerate(sets):
                # Keep set names, flags/reference frame, order and child headers.
                header = self.process.read(address, 56)
                manual, flags = struct.unpack_from('<hI', header, 46)
                item = baseline.sets[si]
                set_name = header[:32].split(b'\0', 1)[0].decode('utf-8', errors='replace')
                if set_name != item.name:
                    raise PendingEdit('A loaded script point set uses a different name. Reload Live View.')
                if (manual, flags & tags.MANUAL_FRAME) != (frame_slot(item.frame, frame_slots), item.flags & tags.MANUAL_FRAME):
                    raise PendingEdit('A loaded script point set uses a different manual frame. Reload Live View.')
                guards.append((address, header))
                points, more = self.block(address+32, 64, 32); guards.extend(more)
                for pi, point in enumerate(points):
                    key = f'{si}:{pi}'
                    raw = self.process.read(point, 64)
                    entry = baseline.points.get(key)
                    name = raw[:32].split(b'\0', 1)[0].decode('utf-8', errors='replace')
                    if (entry is None or entry.name != name
                            or entry.pose != pose(raw)
                            or frame_slot(entry.reference, frame_slots) != struct.unpack_from('<h', raw, 48)[0]):
                        raise PendingEdit('Loaded script points differ from the saved tag. Reload Live View.')
                    self.addresses[key], self.raw[key] = point, raw
        if (not groups and baseline.sets) or self.addresses.keys() != baseline.points.keys():
            raise PendingEdit('Loaded script point identities differ from the saved tag.')
        self.frame_table, self.frame_slots = table.layout, frame_slots
        self.guards = list(dict(guards).items())
        self.current = {key: point.pose for key, point in baseline.points.items()}
        self.prepared = {key: (self.current[key], struct.unpack_from('<hh', raw, 52)) for key, raw in self.raw.items()}

    def baseline(self, revision, base_frames=None):
        if base_frames is not None and (historical := getattr(self, 'frame_baselines', {}).get((revision, base_frames))):
            return historical
        cached = self.baselines.get(revision)
        if cached is None or base_frames is not None and base_frames != cached.frames:
            with read_only_tags(), ScenarioDocument(self.root_path/self.source, tags_root=self.root_path, game='reach', must_exist=True) as doc:
                current = tags.catalog(doc)
                data = doc.tag.write_to_bytes()
            if (current.revision != revision or identity(current) != identity(self.current_catalog)
                    or current.sets != self.current_catalog.sets
                    or base_frames is not None and base_frames != current.frames
                    or not tags.same_used_frames(self.current_catalog, current)
                    or any(point.pose != self.current[key] for key, point in current.points.items())):
                raise PendingEdit('Script points changed outside Blender. Reload the script point editor and Live View.')
            self.baselines[revision] = replace(current, identities=self.current_catalog.identities)
            key = revision, current.frames
            self.frame_baselines[key] = self.baselines[revision]
            self.documents[key] = data
        return self.baselines[revision]

    def apply(self, edit, deadline):
        self.check()
        if edit == self.accepted:
            return ''
        baseline = self.baseline(edit.revision, edit.base_frames)
        try:
            tags.validate(edit, baseline)
        except ValueError as exc:
            raise PendingEdit(str(exc)) from exc
        if self.current_catalog.identities is None and self.current_catalog.sets == baseline.sets:
            self.current_catalog = tags.with_identities(self.current_catalog, edit.base_identities)
        target_catalog = tags.desired(edit, baseline)
        if (target_catalog.sets != self.current_catalog.sets or tags.identities(target_catalog) != tags.identities(self.current_catalog)
                or target_catalog.frames != self.current_catalog.frames
                or any(p.reference != self.current_catalog.points[k].reference for k, p in target_catalog.points.items())):
            from .sapien_script_point_sets import apply
            return apply(self, edit, baseline, deadline)
        desired = {k: p.pose for k, p in target_catalog.points.items()}
        writes, guards, changed = [], list(self.guards), {}
        with read_only_tags(), ExitStack() as stack:
            lookup = None
            for key, target in desired.items():
                if target == self.current[key]:
                    continue
                address = self.addresses[key]
                previous = self.raw[key]
                raw = self.process.read(address, 64)
                # Sapien owns the name-ID and cached sector; spatial authoring stays in Blender.
                if (raw[:32], raw[36:52], raw[56:64]) != (previous[:32], previous[36:52], previous[56:64]):
                    raise native.DataChanged('A script point changed in Sapien. Reopen Live View from Blender.')
                after = bytearray(raw)
                reference = target_catalog.points[key].reference
                struct.pack_into('<3fhh', after, 36, *target.position, frame_slot(reference, self.frame_slots), target.bsp)
                struct.pack_into('<2f', after, 56, *target.facing)
                if (target.position, target.bsp) != (self.current[key].position, self.current[key].bsp):
                    binding = (-1, -1)
                    if reference == -1:
                        if lookup is None:
                            document = stack.enter_context(ScenarioDocument(self.root_path/self.source,
                                tags_root=self.root_path, game='reach', must_exist=True))
                            lookup = SurfaceLookup(document, stack)
                        hit = floor_sector(self.session, (*target.position[:2], target.position[2]+.2), .55, deadline, self.expected)
                        if lookup.check(hit, target.bsp) and hit.bsp == target.bsp:
                            binding = (hit.bsp, hit.sector)
                    struct.pack_into('<hh', after, 52, *binding)
                guards.append((address, raw[:36]))
                writes.append((address+36, raw[36:], bytes(after[36:])))
                changed[key] = bytes(after)
        if writes:
            if getattr(self, 'frame_table', ()):
                current, _, more = read_table(self)
                if current[:len(self.frame_table)] != self.frame_table:
                    raise PendingEdit('Loaded reference frames changed in Sapien. Reload Live View.')
                guards.extend(more)
            native.exchange(self.session, self.expected, guards, writes, deadline)
            for key, raw in changed.items():
                self.raw[key] = raw
                self.current[key] = pose(raw)
                self.prepared[key] = (self.current[key], struct.unpack_from('<hh', raw, 52))
        self.accepted = edit
        self.current_catalog = target_catalog
        return 'Script points updated in Sapien; repeat the command to use the new destination.' if writes else ''
