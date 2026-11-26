"""Bind inspection/actions to an acknowledged Blender objective draft."""
from pathlib import Path
import json


def token(model):
    return json.dumps(model,sort_keys=True,separators=(',',':'))


def signature(writer):
    return token(dict(objectives=writer.accepted,ai_sources=getattr(writer,'ai_reference_source',None),
                      ai_assignments=getattr(writer,'ai_reference_validation',None)))


def acknowledged(controller, source, desired):
    if not controller or controller.closed or controller.failed:
        raise ValueError('Connect Sapien Live View to inspect live edits.')
    if (controller.root/controller.source).resolve()!=Path(source).resolve():
        raise ValueError('The inspector and Sapien are editing different scenarios.')
    if getattr(controller,'objective_error',''):
        raise ValueError(controller.objective_error)
    navigation=getattr(controller,'navigation',None)
    if navigation is not None and navigation.error:
        raise ValueError(navigation.error)
    if controller.dirty or controller.future is not None:
        raise ValueError('Waiting for scenario edits to finish syncing.')
    sampler=getattr(controller,'ai',None)
    if sampler is not None and (sampler.dirty or sampler.errors or sampler.last_error or sampler.structure_pending):
        raise ValueError('Finish pending AI references and assignments before inspecting this task.')
    writer=controller.state.get('objectives')
    if writer is None or writer.accepted!=desired:
        raise ValueError('These objective edits have not been acknowledged by Sapien yet.')
    ai=getattr(writer,'ai',None)
    if ai is not None and (getattr(writer,'ai_reference_source',None)!=ai.source_keys or
            getattr(writer,'ai_reference_validation',None)!=getattr(ai,'task_reference_draft',None)):
        raise ValueError('Finish pending AI references and assignments before inspecting this task.')
    return writer,signature(writer)


def check(authoring):
    if authoring is None:return
    writer,expected=authoring
    if signature(writer)!=expected:
        raise ValueError('The objective draft changed before this inspection or action. Try again after syncing.')
    writer.check()


def followed_squads(controller, name, saved_names):
    """Indices in task authoring space, not compact live or saved squad order."""
    if controller is None:
        return {i for i,n in enumerate(saved_names) if n==name}
    writer=controller.state.get('objectives');ai=controller.state.get('ai')
    source=getattr(writer,'ai_reference_source',None)
    if ai is None or source is None:
        return {i for i,n in enumerate(saved_names) if n==name}
    names={row['key']:row['fields']['name'] for row in ai.model['squads'] if not row.get('deleted')}
    return {i for i,key in enumerate(source['squad']) if names.get(key)==name}
