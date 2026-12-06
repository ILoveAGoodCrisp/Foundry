"""Pair undoable scene checkpoints with guarded, non-undoable disk history."""
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass
from functools import wraps
import json
from pathlib import Path
from typing import Callable

from ...tags import scenario_save_history as tags

EPOCH='foundry_scenario_save_epochs'
_histories={}


@dataclass(frozen=True)
class BlendSave:
    restore: Callable[[], None]
    finish: Callable[[], None]

    def __call__(self):
        self.restore()


def clear():_histories.clear()


def caches():
    from . import mission,mission_dialogue,players,script_points,zone_sets,designer_zones,patrols,air_hints,cues,jump_hints,clusters,decals,decorators,flocks,neuticles,lights,trigger_volumes,boundaries
    return [(m,'_saved') for m in (mission,mission_dialogue,players,script_points,zone_sets,designer_zones,patrols,air_hints,cues,jump_hints,decals,decorators,flocks,neuticles,lights,trigger_volumes)]+[(clusters,'_saved_catalogs'),(boundaries,'_geometry')]


def belongs(key,path,scene=None):
    if isinstance(key,tuple) and key and isinstance(key[0],int) and scene is not None and key[0]!=scene:return False
    return str(path) in (key if isinstance(key,tuple) else (key,))


def cache_snapshot(path,scene=None):
    return {(m.__name__,name):deepcopy({k:v for k,v in getattr(m,name).items() if belongs(k,path,scene)}) for m,name in caches()}


@contextmanager
def cache_scope(path, snapshot, replay, scene=None, *, publish=True):
    previous=[]
    if replay:
        for module,name in caches():
            original=getattr(module,name);replacement=dict(original)
            for key in tuple(replacement):
                if belongs(key,path,scene):replacement.pop(key)
            replacement.update(snapshot.get((module.__name__,name),{}))
            previous.append((module,name,original,replacement));setattr(module,name,replacement)
    success=False
    try:
        yield
        success=True
    finally:
        for module,name,original,replacement in previous:
            if success and publish:
                for key in tuple(original):
                    if belongs(key,path,scene):original.pop(key)
                original.update({k:v for k,v in replacement.items() if belongs(k,path,scene)})
            setattr(module,name,original)


def key(scene,path):return scene.session_uid,str(Path(path).resolve())


def epoch(scene,path):return json.loads(scene.get(EPOCH,'{}')).get(str(path),'0')


def floor_reads(scene,path):
    history=_histories.get(key(scene,path))
    return history.prepare(epoch(scene,path))[0] if history else {}


@contextmanager
def build_snapshot(scene, path):
    """Read a historical draft without changing the live writers' baselines."""
    history = _histories.get(key(scene, path))
    reads, _, cached = history.prepare(epoch(scene, path)) if history else ({}, {}, {})
    with cache_scope(path, cached, bool(reads), scene.session_uid, publish=False):
        yield reads


def restore_pending(scene, path):
    history = _histories.get(key(scene, path))
    return history is not None and epoch(scene, path) != history.disk


@contextmanager
def record_asset_save(scene, path, *, editor_open=False):
    """Journal a normal asset export alongside prior explicit scenario saves."""
    identity = key(scene, path)
    history = _histories.get(identity)
    if (history is None and not editor_open) or tags.current() is not None:
        yield
        return
    if restore_pending(scene, path):
        raise ValueError('Use Save Scenario Tag to publish the restored Blender state before saving this asset.')
    if history is None:
        history = tags.History(epoch(scene, path), path, cache_snapshot(path, scene.session_uid))
    with tags.transaction(file_backed=history.file_backed) as scope:
        yield
        if not scope.committed:
            return
        # An independent edit still requires the editor's ordinary reload. Its
        # bytes cannot be replaced by a checkpoint that predates that edit.
        if any(p in history.expected and tags.revision(previous) != history.expected[p]
               for p, (previous, _) in scope.committed.items()):
            return
        checkpoints = json.loads(scene.get(EPOCH, '{}'))
        checkpoints[str(path)] = history.accept(scope, cache_snapshot(path, scene.session_uid))
        scene[EPOCH] = json.dumps(checkpoints, sort_keys=True)
        _histories[identity] = history


def forget_external(scene,path):
    identity=key(scene,path);history=_histories.get(identity)
    if history and any(tags.disk_revision(p)!=stamp for p,stamp in history.expected.items()):
        _histories.pop(identity)
        markers=json.loads(scene.get(EPOCH,'{}'));markers.pop(str(path),None);scene[EPOCH]=json.dumps(markers)


def notify(context,path,before,after):
    names={'decorators':'decorators','decals':'decals','flocks':'flocks','neuticles':'neuticles','lights':'lights','mission':'mission','players':'players','script_points':'script_points',
           'zone_sets':'zone_sets','designer_zones':'designer_zones','patrols':'patrols',
           'air_hints':'air_hints','cues':'cues','jump_hints':'jumps','clusters':'clusters','trigger_volumes':'triggers',
           'mission_dialogue':'mission_dialogue'}
    changed={names[module.rsplit('.',1)[-1]] for (module,cache),values in after.items()
             if module.rsplit('.',1)[-1] in names and values!=before.get((module,cache),{})}
    if not changed:return
    from .. import game_view
    controller=getattr(game_view._live,'sapien_sync',None)
    if not controller or controller.view.scene!=context.scene or (controller.root/controller.source).resolve()!=path.resolve():return
    # Historical cache adoption can change the live edit's namespace even if
    # Undo already restored identical RNA values. Require a fresh acknowledgement.
    for name in changed:
        sampler=getattr(controller,name,None)
        if sampler is None:continue
        sampler.dirty=True
        if hasattr(sampler,'due'):sampler.due=0.
        if hasattr(sampler,'sent'):sampler.sent=None


def saving(function):
    @wraps(function)
    def run(context,source,**options):
        from .trigger_volumes import source_path
        path,_=source_path(source);scene=context.scene;identity=key(scene,path)
        marker=scene.get(EPOCH,'{}');current=epoch(scene,path)
        history=_histories.get(identity)
        if history is None:
            history=_histories[identity]=tags.History(current,path,cache_snapshot(path,scene.session_uid))
        before=deepcopy(history)
        previous_caches=cache_snapshot(path,scene.session_uid)
        reads,expected,cached=history.prepare(current)
        try:
            with cache_scope(path,cached,bool(reads),scene.session_uid),tags.transaction(reads,expected,file_backed=history.file_backed) as scope:
                result=function(context,source,**options)
                next_caches=cache_snapshot(path,scene.session_uid)
                value=history.accept(scope,next_caches)
                if scope.committed:
                    markers=json.loads(marker);markers[str(path)]=value;scene[EPOCH]=json.dumps(markers,sort_keys=True)
        except BaseException:
            _histories[identity]=before;scene[EPOCH]=marker
            with cache_scope(path,previous_caches,True,scene.session_uid):pass
            raise
        if reads:notify(context,path,previous_caches,next_caches)
        message,rollback=result
        if scope.committed and message.endswith(' is up to date.'):
            message=f'Saved {path.name} · Restored Blender scenario state.'
            result=message,rollback
        if rollback:
            def restore():
                rollback();_histories[identity]=before;scene[EPOCH]=marker
                with cache_scope(path,previous_caches,True,scene.session_uid):pass
                notify(context,path,next_caches,previous_caches)
            return message,BlendSave(restore, rollback.finish) if isinstance(rollback, BlendSave) else restore
        return result
    return run
