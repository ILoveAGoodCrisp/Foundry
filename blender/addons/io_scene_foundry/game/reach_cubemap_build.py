"""Capture Reach cubemaps in an independent TagTest working directory."""
from concurrent.futures import CancelledError
from dataclasses import replace
from pathlib import Path
from shutil import rmtree
from uuid import uuid4

from . import reach_tagtest_job, remote_farm
from ..tags import scenario_cubemap_build as tags
from ..tags.backend import read_only_tags
from ..tags.scenario import ScenarioDocument
from ..tags.scenario_save_history import transaction


def build(executable, project, root, path, edit, reads, convert, cancelled, progress, *, scope=(), zone_edit=None):
    key = 'foundry_cubemaps_' + uuid4().hex[:16]
    relative = Path(key)
    scratch = root / relative
    if scratch.resolve() != scratch or scratch.parent != root:
        raise ValueError('Invalid private cubemap capture directory.')

    def check():
        if cancelled.is_set():
            raise CancelledError('Cubemap generation cancelled.')

    with transaction(reads), read_only_tags(), ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as doc:
        check()
        progress('Preparing the cubemap capture…')
        plan = tags.prepare(doc, edit, scope, zone_edit)
        check()
        target = scratch / path.name
        scenario = str(target.relative_to(root).with_suffix(''))
        scratch.mkdir(exist_ok=False)
        try:
            with reach_tagtest_job.working_directory(project, root, 'foundry_cubemaps_') as working:
                capture = working / 'cubemaps'
                target.write_bytes(doc.tag.write_to_bytes())
                files = capture_sources(executable, working, capture, scenario, cancelled, progress)
                check()
                with ScenarioDocument(target, tags_root=root, game='reach', must_exist=True) as private:
                    # Capture used the existing reflections. Redirect every binding
                    # before Tool conversion, including BSPs with no new faces.
                    temporary = tags.scratch_bindings(private, relative)
                    manifest = tags.source_manifest(capture, files, len(plan.points), temporary)
                    private.tag.write_atomic(target)
                captured = {point for points in manifest.values() for point in points}
                plan = replace(plan, missing=tuple(i for i in range(len(plan.points)) if i not in captured))
                if scope:
                    manifest = {bsp: points for bsp, points in manifest.items() if bsp in scope}
                    if not manifest:
                        raise ValueError('Reach did not capture reflections for the selected BSPs.')
                    # The native command always renders every BSP. Restrict the
                    # private conversion inputs after validating every face path.
                    for face in files:
                        check()
                        if int(face.parent.name[3:]) not in manifest:
                            face.unlink()
                progress('Converting captured cubemap faces…')
                output = convert(working, scenario, capture)
                check()
                return tags.collect(doc, plan, temporary, manifest, output)
        finally:
            if scratch.resolve() == scratch:
                rmtree(scratch)


def capture_sources(executable, working, directory, scenario, cancelled, progress):
    progress('Opening the private TagTest capture…')
    with reach_tagtest_job.open_scenario(executable, working, scenario, cancelled) as session:
        future = remote_farm.capture(session, 'cubemap', directory, (), cancelled, progress)
        while not future.done() and not cancelled.is_set():
            cancelled.wait(.15)
        if cancelled.is_set():
            raise CancelledError('Cubemap generation cancelled.')
        return future.result()
