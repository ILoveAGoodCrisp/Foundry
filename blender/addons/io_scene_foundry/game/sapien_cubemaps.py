"""Update existing cubemap rows in the verified Reach Sapien build."""
from dataclasses import replace
from pathlib import Path
import struct

from . import sapien_sync_native as native
from .sapien_authoring import Memory, root_layout
from .sapien_edit_status import ReloadRequired, UnsupportedEdit
from .sapien_script_point_sets import Staging
from ..tags import scenario_cubemaps as tags
from ..tags import scenario_lighting_resource_merge as resources
from ..tags.backend import read_only_tags
from ..tags.scenario import ScenarioDocument
from ..tags.scenario_markers import block_definition


RELOAD = 'Reload Live View to apply the saved cubemap point list in Sapien.'


class Cubemaps(Memory):
    def __init__(self, session, root, source):
        super().__init__(session)
        native.require_ready(self.process)
        with read_only_tags(), ScenarioDocument(Path(root) / source, tags_root=root, game='reach', must_exist=True) as doc:
            resources.check_live(doc, resources.CUBE_GROUP)
            self.keys = tags.bsp_keys(doc)
            self.current = tags.read(doc)
        offset, stride = root_layout()[tags.BLOCK]
        if stride != 32:
            raise UnsupportedEdit('Unexpected Reach cubemap row layout')
        self.header = self.root + offset
        self.limit = block_definition('reach', tags.BLOCK)['max_count']
        self.staging = object.__new__(Staging)
        self.staging.owner, self.staging.strings = self, {'': 0}
        self.baseline = self.current
        self.bound = False

    def scalars(self, point):
        if not 0 <= point.resolution < len(tags.RESOLUTIONS):
            raise ValueError('Invalid cubemap resolution')
        bsps = tags.manual_indices('reach', point, self.keys)
        return struct.pack('<3fHH', *tags.float_position(point.position), point.resolution,
                           sum(1 << i for i in bsps))

    def apply(self, edit, deadline):
        self.check()
        before, desired, indices = edit
        if (indices != tuple(range(len(self.current))) or
                before != self.baseline and self.current != before or
                any(a.references != b.references for a, b in zip(self.current, desired))):
            # The engine can keep references to baked cubemap indices. Apply
            # structural edits by reloading the saved scenario and its resources.
            raise ReloadRequired(RELOAD)
        previous = self.current
        if self.bound and previous == desired:
            self.baseline = before
            return ''

        addresses, guards = self.block(self.header, 32, self.limit)
        if len(addresses) != len(previous):
            raise ReloadRequired(RELOAD)
        old_scalars = [self.scalars(point) for point in previous]
        new_scalars = [self.scalars(point) for point in desired]
        names = [point.name for point in (*previous, *desired)]
        if any(len(name) > 127 or not name.isascii() or '\0' in name for name in names):
            raise ReloadRequired('Save the scenario and reload Live View to apply this cubemap name.')
        self.staging.intern(names, deadline)
        writes = []
        for address, old, new, before_bytes, after_bytes in zip(addresses, previous, desired, old_scalars, new_scalars):
            raw = self.process.read(address, 20)
            name_id, = struct.unpack_from('<I', raw)
            if (raw[4:] != before_bytes or
                    (name_id != self.staging.strings[old.name] and (old.name or name_id != 0xffffffff))):
                raise ReloadRequired('Sapien cubemap points differ from the loaded tag. Reload Live View.')
            desired_bytes = (raw[:4] if old.name == new.name else
                             struct.pack('<I', self.staging.strings[new.name])) + after_bytes
            if raw != desired_bytes:
                writes.append((address, raw, desired_bytes))
        if writes:
            native.exchange(self.session, self.expected, guards, writes, deadline)
        # Use tag-form BSP paths so an on-disk save and its acknowledgement
        # can advance the Blender baseline after the same live edit.
        self.current = tuple(replace(p, bsps=tuple(self.keys[i] if i < len(self.keys) and self.keys[i] else f'#{i}'
                             for i in tags.manual_indices('reach', p, self.keys))) for p in desired)
        self.baseline = before
        self.bound = True
        return 'Cubemap points updated in Sapien.' if writes else ''
