"""Blender-authoritative packed decorator sources and compiled live geometry."""
from concurrent.futures import CancelledError
from dataclasses import dataclass, replace
from pathlib import Path,PureWindowsPath
import struct
import time

from .sapien_authoring import Memory
from .sapien_decorator_state import Identities
from .sapien_script_point_sets import Staging
from .sapien_staging import Arena
from .sapien_palettes import Dependencies,tag_path
from .sapien_objective_tree import PendingEdit
from .sapien_edit_status import issue
from . import sapien_sync_native as native,sapien_decorator_cache as cache
from ..tags import scenario_decorator_edits as tags
from ..tags.backend import read_only_tags
from ..tags.scenario import ScenarioDocument


LINKED = 'Merge Decorators and reopen Live View before editing the split decorator data.'


@dataclass(frozen=True)
class ReverseScope:
    before: tuple
    after: tuple
    bsps: tuple
    owners: frozenset[int]
    generations: bytes
    active: int
    clones: tuple[int, ...]

    @staticmethod
    def source_key(model):
        return tags.render_values(model), tuple((row.uid, row.ids, row.surface_signature) for row in model.sets)

    def matches(self, before, after, bsps, generations, active, clones):
        return (before == self.after and after == self.before and bsps == self.bsps
                and generations == self.generations and active == self.active and clones == self.clones)


def edit_issue(exc):
    if isinstance(exc,native.DataChanged):
        exc=native.DataChanged('Sapien changed during the decorator update. Retry Decorator Sync to recheck the Blender draft.')
    result=issue(exc,'Decorators pending: ')
    result.retry_after_streaming=isinstance(exc,cache.StreamingChanged)
    return result


class Decorators(Memory):
    def __init__(self,session,root,source,deadline):
        super().__init__(session);native.require_ready(self.process)
        self.root_path,self.source_path=Path(root),source
        with read_only_tags():self.document=ScenarioDocument(self.root_path/source,tags_root=root,game='reach',must_exist=True)
        self.current=tags.catalog(self.document);self.identities=Identities(self.current);self.model=self.identities.model
        self.dependencies=Dependencies(self.document);self.loaded={};self.assets={}
        self.staging=object.__new__(Staging);self.staging.owner,self.staging.strings=self,{'':0}
        self.accepted=None;self.authored_bsps=frozenset();self._published=False;self.generations=self.generation()
        self.refresh_source=False
        self.reverse_scope = None
        try:
            linked = tags.linked_source(self.document)
        except (OSError, RuntimeError, ValueError) as exc:
            raise PendingEdit(str(exc)) from exc
        stored = tags.catalog(self.document, self.model, source=linked[0].root()) if linked is not None else self.model
        self.held_resource = tags.values(stored) != tags.values(self.model)
        self.capture(stored if self.held_resource else self.model,deadline)

    def generation(self):
        data=self.process.read(self.process.sapien_sync_callback+native.DECORATOR_EPOCHS,128)
        if any(data[64:]):raise cache.StreamingChanged('Waiting for Sapien to finish rebuilding decorator geometry.')
        return data[:64]

    def streamed_edits(self, generation):
        return frozenset(index for index in self.authored_bsps
                         if generation[index*4:index*4+4] != self.generations[index*4:index*4+4])

    def query(self,opcode,path,group,deadline):
        text=str(PureWindowsPath(tag_path(path)).with_suffix('')).encode('ascii')+b'\0'
        at=self.process.sapien_sync_callback+native.SCRATCH+0x800
        self.process.write(at,text)
        return self.staging.operations([(opcode,self.document.api.parse_group_tag(group),at,0,0)],deadline)[0]

    def resident(self,path,deadline):
        extension=PureWindowsPath(path).suffix[1:]
        group=next((g for g,e in self.dependencies.groups.items() if e==extension),None)
        return group is not None and self.query(10,path,group,deadline)!=0xffffffff

    def palette(self,model,deadline):
        self.staging.intern([p.name for p in model.palette],deadline)
        return b''.join(struct.pack('<I16h',self.staging.strings[p.name],
            *(v for key,weight in zip(p.sets,p.weights) for v in (tags.ordinal(model.sets,key),weight))) for p in model.palette)

    def capture(self,model,deadline,*,reuse=False):
        previous = self.physical if reuse else None
        source = cache.Source(self, previous=previous)
        if bool(struct.unpack_from('<I',source.header)[0])!=model.present or len(source.sets)!=len(model.sets):
            raise PendingEdit('Loaded decorator sources differ from Blender. Reload Set Dressing and Live View.')
        for index,(physical,expected) in enumerate(zip(source.sets,model.sets)):
            verified = previous is not None and index < len(previous.sets) and physical is previous.sets[index]
            if (physical.path.casefold()!=PureWindowsPath(expected.path).as_posix().casefold()
                    or len(physical.rows)!=len(expected.rows)
                    or (not verified and tags.Set(expected.uid,physical.path,physical.rows,expected.ids).signature!=expected.signature)):
                raise PendingEdit('Loaded decorator points differ from Blender. Reload Set Dressing and Live View.')
            if physical.path and physical.datum!=0xffffffff:
                self.loaded[physical.path]=physical.datum
                if physical.path not in self.assets:
                    from ..tags.scenario_decorator_points import asset_signature
                    self.assets[physical.path]=asset_signature(self.root_path,physical.path)
        if model.present and (source.group[80:128]!=model.group[80:128] or source.palette!=self.palette(model,deadline)):
            raise PendingEdit('Loaded decorator frames or brush palettes differ from Blender. Reload Set Dressing and Live View.')
        self.physical=source
        if not reuse:
            self.refresh_source = False

    def prepare(self,model,deadline):
        from ..tags.scenario_decorator_points import asset_signature
        for path in dict.fromkeys(s.path for s in model.sets if s.path in self.assets):
            if asset_signature(self.root_path,path)!=self.assets[path]:
                raise PendingEdit('A resident decorator set or render model changed on disk. Reload Live View to load its new pose data; Blender edits are retained.')
        missing=tuple(dict.fromkeys(s.path for s in model.sets if s.path and s.path not in self.loaded))
        self.dependencies.validate(missing,deadline,lambda p:self.resident(p,deadline))
        for path in missing:
            datum=self.query(8,path,'dctr',deadline);self.check()
            if datum==0xffffffff:raise PendingEdit('Sapien could not load '+path+'; existing decorators remain unchanged.')
            self.loaded[path]=datum;self.assets[path]=asset_signature(self.root_path,path)

    def update_brush(self, model, group, generation, deadline, *, check_cancel=None):
        """Publish brush and palette scalars into their existing allocation."""
        source = self.physical
        if (not self.model.present or not model.present or self.model.sets != model.sets
                or group[80:128] != source.group[80:128]
                or len(model.palette) * 36 != len(source.palette)):
            return False

        # Reach stores 72 bytes of brush options before the generated counts
        # and shared frame. Palette rows contain a string ID and selectors.
        brush = bytes(group[:72])
        palette = self.palette(model, deadline)
        writes = []
        for address, old, new, stride in (
            (source.group_address, source.group[:72], brush, 4),
            (source.palette_address, source.palette, palette, 36),
        ):
            for offset in range(0, len(old), stride):
                previous = old[offset:offset+stride]
                desired = new[offset:offset+stride]
                if previous != desired:
                    writes.append((address+offset, previous, desired))
        epochs = self.process.sapien_sync_callback + native.DECORATOR_EPOCHS
        native.exchange(self.session, self.expected, [*source.guards, (epochs, generation + bytes(64))],
                        writes, deadline, before_submit=check_cancel)
        self._published = bool(writes)
        source.acknowledge_brush(brush, palette)
        self.generations = generation
        return True

    def rebuild(self,model,deadline,*,geometry=True,active_scope=None,check_cancel=None):
        if check_cancel is not None:check_cancel()
        self.prepare(model,deadline)
        if check_cancel is not None:check_cancel()
        before=self.physical;generation=self.generation()
        streamed = self.streamed_edits(generation)
        group=bytearray(before.group);group[:128]=model.group
        struct.pack_into('<2i',group,36,tags.ordinal(model.palette,model.current_palette),tags.ordinal(model.sets,model.current_set))
        if (not geometry and active_scope is None and not streamed
                and self.update_brush(model, group, generation, deadline, check_cancel=check_cancel)):
            return 'Decorator brush palettes and settings updated in Sapien.'
        arena=Arena(self);candidates=[]
        try:
            # A source-only edit keeps the engine's derived pose/cache bytes.
            # Render equality includes the ordered paths and authored poses.
            from ..tags.scenario_decorator_points import cached_rows,changed_bsps
            affected=changed_bsps(self.model,model,tuple(s.rows for s in before.sets)) if geometry else frozenset()
            previous={s.uid:(s,physical.rows) for s,physical in zip(self.model.sets,before.sets)}
            same_frame=model.group[80:128]==self.model.group[80:128]
            sets=[]
            for s in model.sets:
                if check_cancel is not None:check_cancel()
                old,physical=previous.get(s.uid,(None,b''))
                rows=cached_rows(old,s,physical,same_frame=same_frame)
                sets.append(cache.Set(s.path,self.loaded.get(s.path,0xffffffff),rows))
            sets=tuple(sets)
            if check_cancel is not None:check_cancel()
            tree=cache.Tree(self,arena,before,sets,self.palette(model,deadline),bytes(group),deadline,present=model.present)
            refs,guards=self.block(self.root+0x50,172,16)
            guards=[*before.guards,*guards,(self.process.sapien_sync_callback+native.DECORATOR_EPOCHS,generation),
                    (self.process.sapien_sync_callback+native.DECORATOR_EPOCHS+64,bytes(64))]
            active=self.staging.operations([(19,0,0,0,0)],deadline)[0]
            scope = None
            if geometry and active_scope is None and (affected or self.reverse_scope is not None):
                # The packed source keeps only one owner even when Reach
                # renders the placement on several cloned BSPs.
                clone_fields = [(ref+0x78,self.process.read(ref+0x78,4)) for ref in refs]
                guards.extend(clone_fields)
                clones = tuple(struct.unpack('<I', data)[0] for _, data in clone_fields)
                previous, desired = ReverseScope.source_key(self.model), ReverseScope.source_key(model)
                if (affected is None and self.reverse_scope is not None
                        and self.reverse_scope.matches(previous, desired, model.bsps, generation, active, clones)):
                    affected = self.reverse_scope.owners
                if affected:
                    scope = ReverseScope(previous, desired, model.bsps, affected, generation, active, clones)
                    affected = cache.cloned_scope(affected, clones)
            edited_bsps = frozenset(range(len(model.bsps))) if affected is None else affected
            affected = edited_bsps | streamed
            if active_scope is not None:
                if active != active_scope:
                    raise cache.StreamingChanged('The active BSPs changed before the decorator rebuild.')
                affected = frozenset(i for i in range(len(model.bsps)) if active_scope & (1 << i))
            for i,(reference,path) in enumerate(zip(refs,model.bsps,strict=True)):
                if i not in affected:continue
                if check_cancel is not None:check_cancel()
                raw=self.process.read(reference,16);guards.append((reference,raw))
                datum=struct.unpack_from('<I',raw,12)[0]
                if datum==0xffffffff:
                    if active&(1<<i):raise PendingEdit('An active decorator BSP is not resident.')
                    continue
                try:bound=cache.BSP(self,arena,tree,i,datum,path,generation)
                except PendingEdit:
                    if active&(1<<i):raise
                    continue
                if any(c.bsp==bound.bsp for c in candidates):raise PendingEdit('Decorator BSP references share a loaded root; use distinct BSP contexts.')
                candidates.append(bound);bound.prepare(deadline,check_cancel=check_cancel)
            guards.extend(g for c in candidates for g in c.guards);guards.extend(arena.guards)
            writes=tree.changes()+[w for c in candidates for w in c.changes()]
            if active_scope is not None and self.staging.operations([(19,0,0,0,0)],deadline)[0] != active_scope:
                raise cache.StreamingChanged('The active BSPs changed during the decorator rebuild.')
            native.exchange(self.session,self.expected,guards,writes,deadline,before_submit=check_cancel)
            self._published=True
            for c in candidates:c.published=True
            tree.published()
            expected=bytearray(generation)
            for c in candidates:
                at=c.index*4;struct.pack_into('<I',expected,at,(struct.unpack_from('<I',expected,at)[0]+1)&0xffffffff)
            if active_scope is not None:
                # An explicit active build does not acknowledge pending repairs
                # of caches in other BSPs that may still be resident.
                for i in streamed - affected:
                    expected[i*4:i*4+4] = self.generations[i*4:i*4+4]
            self.model=model;self.generations=bytes(expected)
            # Retain even unloaded owners and clones for later zone switches.
            self.authored_bsps |= edited_bsps
            self.capture(model,deadline)
            if geometry:
                # A successful bounded erase already identified every BSP that
                # can render its points. Keep that scope for an exact undo.
                self.reverse_scope = replace(scope, generations=self.generations) if scope else None
        finally:
            cleanup_deadline=max(deadline,time.monotonic()+1)
            for c in candidates:c.close(cleanup_deadline)
            arena.close(cleanup_deadline)
        if active_scope is not None:
            return {candidate.index: candidate.count for candidate in candidates}
        return ('Decorator sources and compiled geometry updated in Sapien.' if geometry or streamed
                else 'Decorator brush palettes and settings updated in Sapien.')

    def regenerate(self, edit, deadline, cancelled, *, expected_mask=None):
        """Regenerate active render caches from the acknowledged Blender draft."""
        def check_cancel():
            if cancelled.is_set():
                raise CancelledError('Decorator cache rebuild cancelled.')

        self.check()
        check_cancel()
        if self.held_resource:
            raise PendingEdit(LINKED)
        if edit != self.accepted:
            raise PendingEdit('Wait for Sapien to apply the current Blender decorator draft.')
        if not self.model.present:
            raise PendingEdit('The scenario has no decorator source group.')
        mask = self.staging.operations([(19,0,0,0,0)],deadline)[0]
        if not mask or mask >> len(self.model.bsps):
            raise PendingEdit('Wait for Sapien to load the active structure BSPs.')
        if expected_mask is not None and mask != expected_mask:
            raise cache.StreamingChanged('The requested decorator BSPs are no longer active.')
        self._published = False
        try:
            self.capture(self.model,deadline)
            return self.rebuild(self.model,deadline,geometry=False,active_scope=mask,check_cancel=check_cancel)
        except Exception:
            if self._published:
                self.process.sapien_sync_uncertain = True
            raise

    def apply(self, edit, deadline, *, check_cancel=None):
        self.check();self._published=False
        if check_cancel is not None:
            check_cancel()
        if self.held_resource:
            if tags.values(edit.before) != tags.values(edit.after):
                raise PendingEdit(LINKED)
            self.accepted = edit
            return ''
        try:
            generation = self.generation()
            streamed = generation != self.generations
            repair = self.streamed_edits(generation)
            if edit == self.accepted:
                if not streamed:
                    return ''
                self.capture(self.model,deadline)
                if repair:
                    return self.rebuild(self.model, deadline, geometry=False, check_cancel=check_cancel)
                self.generations = generation
                return ''
            identities,effective=self.identities.plan(edit.before,edit.after)
            try:tags.validate(effective,effective.before,self.root_path)
            except ValueError as exc:raise PendingEdit(str(exc)) from exc
            changed = not tags.same_values(effective.after, self.model)
            # Only reuse placement bytes when the next step will submit a
            # guarded transaction. A no-op acknowledgement still reads back
            # the live model. Streaming and conflicts refresh the snapshot.
            self.capture(self.model, deadline, reuse=changed and not streamed and not self.refresh_source)
            message=''
            if changed or repair:
                geometry = tags.render_values(effective.after) != tags.render_values(self.model)
                message = self.rebuild(effective.after, deadline, geometry=geometry, check_cancel=check_cancel)
            elif streamed:
                self.generations = generation
            self.identities,self.model,self.current,self.accepted=identities,effective.after,edit.after,edit
            return message
        except Exception as exc:
            if self._published:self.process.sapien_sync_uncertain=True
            elif isinstance(exc,native.DataChanged):
                self.refresh_source = True
                self.reverse_scope = None
                if self.generation()!=self.generations:
                    raise cache.StreamingChanged('The BSP streamed while decorators were being prepared. Blender will retry against the new geometry.') from exc
            raise
