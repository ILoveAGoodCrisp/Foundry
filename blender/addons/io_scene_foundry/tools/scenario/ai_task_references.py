"""Task selectors share the current Blender squad/group draft, including new rows."""
import json
from functools import lru_cache
from pathlib import Path

from ...tags import scenario_ai_task_refs as tags

_names = {}


def clear(scene=None):
    if scene is None:
        _names.clear()
        decode.cache_clear()
    else:
        for key in tuple(_names):
            if key[0] == scene.as_pointer():_names.pop(key,None)

@lru_cache(maxsize=8)
def decode(text):
    return json.loads(text)


def models(scene, source=None, root=None):
    draft = getattr(scene, 'nwo_ai_authoring', None)
    objective = getattr(scene, 'nwo_objective_draft', None)
    if source is None and objective:
        source, root = objective.source, objective.tags_root
    if (not draft or not draft.data or not source or Path(draft.source) != Path(source)
            or root is not None and Path(draft.root) != Path(root)):
        return None
    return decode(draft.baseline), decode(draft.data)


def sources(scene, *, baseline=False, source=None, root=None):
    pair = models(scene, source, root)
    return tags.keys(pair[0 if baseline else 1]) if pair else None


def identity(scene, kind, index):
    current = sources(scene)
    values = current[kind] if current else []
    return values[index] if 0 <= index < len(values) else ''


def resolve(scene, kind, index, key):
    pair = models(scene)
    if not pair:
        return index
    before, after = map(tags.keys, pair)
    return tags.project(index, key, before[kind], after[kind])


def projector(scene):
    pair = models(scene)
    if not pair:
        return lambda kind,index,key:index
    before, after = map(tags.keys,pair)
    targets = {kind:{key:i for i,key in enumerate(values)} for kind,values in after.items()}
    def resolve(kind,index,key):
        if not key:
            if not 0 <= index < len(before[kind]):
                return index
            key = before[kind][index]
        return targets[kind].get(key,-1)
    return resolve


def names(scene, kind, fallback):
    key=scene.as_pointer(),kind
    draft=getattr(scene,'nwo_ai_authoring',None)
    objective=getattr(scene,'nwo_objective_draft',None)
    cached=_names.get(key)
    # RNA changes and undo invalidate this cache. Drawing must not copy/decode
    # the whole AI draft merely to display a squad or group label.
    if (cached and draft and objective
            and cached[:2] == (draft.source, draft.root) == (objective.source, objective.tags_root)):
        return cached[2]
    pair = models(scene)
    if not pair:
        return tuple(fallback)
    draft=scene.nwo_ai_authoring
    from .ai_authoring import KEY, scene_draft_collections
    owners = {c[KEY]: c for c in scene_draft_collections(scene)}
    result = tuple(owners[row['key']].nwo_ai_group.tag_name if row['key'] in owners else
                 row['name'] if kind == 'group' else row['fields']['name']
                 for row in pair[1]['groups' if kind == 'group' else 'squads'])
    _names[key]=draft.source,draft.root,result
    return result


def validation(scene):
    pair = models(scene)
    if not pair:
        return None
    from .ai_authoring import KEY, scene_draft_collections
    owners = {c[KEY]:c for c in scene_draft_collections(scene)}
    squads=[]
    for row in pair[1]['squads']:
        owner=owners.get(row['key'])
        fields=dict(row['fields'])
        if owner:
            fields['name']=owner.nwo_ai_group.tag_name
            fields['initial objective']=int(owner.nwo_ai_group.objective or '-1')
            fields['initial task']=int(owner.nwo_ai_group.task or '-1')
        squads.append(dict(key=row['key'],fields={k:fields[k] for k in ('name','initial objective','initial task')}))
    return dict(squads=squads)


def changed(context):
    if context is None:
        return
    clear(context.scene)
    if not models(context.scene):return
    from . import objective_draft
    objective_draft.changed(context.scene.nwo_objective_draft, context)
