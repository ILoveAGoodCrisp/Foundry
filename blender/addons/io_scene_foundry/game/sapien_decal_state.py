"""Stable decal/palette keys across compact saves, editor reload and Undo."""
from dataclasses import dataclass, replace
from hashlib import sha256
from uuid import uuid4

from ..tags import scenario_decals as tags
from .sapien_hint_state import persisted
from .sapien_objective_tree import PendingEdit


def values(cat):
    indices = {p.uid:i for i,p in enumerate(cat.palette)}
    return persisted((cat.bsps,tuple(p.path for p in cat.palette),
                      tuple((indices.get(r.palette,r.palette),r.position,r.rotation,r.scale,r.bsps) for r in cat.rows)))


def keys(cat): return tuple(p.uid for p in cat.palette),tuple(r.uid for r in cat.rows)


@dataclass(frozen=True)
class Space:
    before: tags.Catalog
    model: tags.Catalog
    palette: dict
    rows: dict


class Identities:
    def __init__(self,cat):
        self.current = cat; self.tokens = {}; self.spaces = {}
        palette = {p.uid:uuid4().hex for p in cat.palette}
        rows = {r.uid:uuid4().hex for r in cat.rows}
        self.model = self.translate(cat,palette,rows,{},{})
        self.active = self.token(cat)
        self.spaces[self.active] = Space(cat,self.model,palette,rows)

    def token(self,cat):
        # UI baselines are immutable, cached catalogs. Do not re-encode the
        # entire map's decal data for every mouse movement.
        found = self.tokens.get(id(cat))
        if found is not None and found[0] is cat: return found[1]
        key = sha256(tags.encode(cat).encode()).hexdigest()
        self.tokens[id(cat)] = cat,key
        return key

    @staticmethod
    def translate(cat,palette,rows,old_palette,old_rows):
        ps=[]; rs=[]
        for p in cat.palette:
            key=palette[p.uid]; previous=old_palette.get(key)
            ps.append(previous[1] if previous and previous[0]==p else replace(p,uid=key))
        for r in cat.rows:
            key=rows[r.uid]; target=palette.get(r.palette,r.palette); previous=old_rows.get(key)
            if previous and previous[0]==r and previous[1].palette==target: rs.append(previous[1]); continue
            rs.append(replace(r,uid=key,palette=target,position=persisted(r.position),rotation=persisted(r.rotation),scale=persisted(r.scale)))
        return replace(cat,palette=tuple(ps),rows=tuple(rs))

    def plan(self,before,after):
        for cat in (before,after):
            ps=[p.uid for p in cat.palette]; rs=[r.uid for r in cat.rows]
            if (any(not k for k in (*ps,*rs)) or len(set(ps))!=len(ps) or len(set(rs))!=len(rs) or set(ps)&set(rs)):
                raise PendingEdit('Duplicate decal or palette identity. Use the Set Dressing controls.')
        result=object.__new__(type(self)); result.tokens=self.tokens; result.spaces=dict(self.spaces)
        source=self.token(before); space=self.spaces.get(source)
        if space is None:
            # Save/reimport can renumber every UID. A known saved baseline
            # retains the keys of deleted rows even while current edits differ.
            model=None; inherited=None
            if values(before)==values(self.current):
                model=self.model
                if keys(before)==keys(self.current): inherited=self.spaces[self.active]
            else:
                for candidate in reversed(tuple(self.spaces.values())):
                    if candidate.before.revision==before.revision and values(candidate.before)==values(before):
                        model=candidate.model
                        if keys(candidate.before)==keys(before): inherited=candidate
                        break
            if model is None:
                raise PendingEdit('The saved decal namespace differs from acknowledged Blender data. Reload the scenario in Live View.')
            palette=dict(zip((p.uid for p in before.palette),(p.uid for p in model.palette)))
            rows=dict(zip((r.uid for r in before.rows),(r.uid for r in model.rows)))
            if inherited is not None:
                # A Save keeps the existing Blender UID namespace, including
                # tombstones needed when Undo restores a deleted row. Reimport
                # may reuse ordinal UIDs for different rows, so only inherit
                # when the complete surviving UID sequences still agree.
                palette={**inherited.palette,**palette}; rows={**inherited.rows,**rows}
            translated=self.translate(before,palette,rows,{},{})
            space=Space(before,translated,palette,rows)
        palette=dict(space.palette); rows=dict(space.rows)
        for p in after.palette:
            if p.uid not in palette: palette[p.uid]=uuid4().hex
        for r in after.rows:
            if r.uid not in rows: rows[r.uid]=uuid4().hex
        result.spaces[source]=replace(space,palette=palette,rows=rows)
        old_palette={b.uid:(a,b) for a,b in zip(self.current.palette,self.model.palette)}
        old_rows={b.uid:(a,b) for a,b in zip(self.current.rows,self.model.rows)}
        try: result.model=self.translate(after,palette,rows,old_palette,old_rows)
        except (ValueError,OverflowError) as exc: raise PendingEdit('Invalid decal transform.') from exc
        result.current=after; result.active=source
        return result,tags.Edit(space.model,result.model)
