"""Export Excession's object type bitvector from a saved Reach multiplayer map."""
from concurrent.futures import CancelledError
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import monotonic

from ..tags import scenario_multiplayer_catalogs as catalogues, scenario_world_references as references
from ..tags.backend import read_only_tags
from ..tags.scenario import ScenarioDocument
from ..tags.scenario_save_history import disk_revision
from . import reach_tagtest_job


FILENAME = 'multiplayer_object_types.bin'
BITVECTOR_SIZE = 256


def inspect_inputs(path, root):
    scenario_stamp = disk_revision(path)
    if scenario_stamp is None:
        raise ValueError('Save the scenario tag before exporting multiplayer metadata.')
    with read_only_tags(), ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as document:
        if document.scenario_type() != 1:
            raise ValueError('Multiplayer metadata requires a multiplayer scenario.')
        assigned = references.read_reference(document, catalogues.OBJECT_TYPES[0])
        inherited = catalogues.project_catalogue_path(document)
        if not (assigned or inherited):
            raise ValueError('Assign a Multiplayer Object Types tag before exporting.')
    inputs = [(path, scenario_stamp)]
    for relative in dict.fromkeys(('globals/globals.globals', assigned, inherited)):
        if relative:
            file = root / relative
            stamp = disk_revision(file)
            if stamp is None:
                raise ValueError(f'The saved project references a missing tag: {relative}')
            inputs.append((file, stamp))
    return tuple(inputs)


def check_inputs(inputs):
    if any(disk_revision(path) != stamp for path, stamp in inputs):
        raise ValueError('The scenario or its catalogue changed during the export. Export the saved map again.')


def build(executable, project, root, path, inputs, cancelled, progress):
    check_inputs(inputs)
    relative = path.relative_to(root).with_suffix('').as_posix()
    with reach_tagtest_job.working_directory(project, root, 'foundry_motl_') as working:
        progress('Loading the saved map in a private TagTest session…')
        with reach_tagtest_job.open_scenario(executable, working, relative, cancelled, multiplayer=True) as session:
            if cancelled.is_set():
                raise CancelledError('Multiplayer metadata export cancelled.')
            progress('Generating the multiplayer object type bitvector…')
            session.execute('(motl_dump_bitvector_for_scenario)', timeout=20)
            output = working / FILENAME
            deadline = monotonic() + 10
            while monotonic() < deadline and not cancelled.is_set():
                try:
                    data = output.read_bytes()
                except FileNotFoundError:
                    pass
                else:
                    if len(data) == BITVECTOR_SIZE:
                        check_inputs(inputs)
                        return data
                    if len(data) > BITVECTOR_SIZE:
                        break
                cancelled.wait(.1)
    if cancelled.is_set():
        raise CancelledError('Multiplayer metadata export cancelled.')
    raise ValueError('TagTest did not produce a complete multiplayer object type bitvector.')


def publish(destination, stamp, data, inputs):
    check_inputs(inputs)
    temp = None
    try:
        with NamedTemporaryFile(dir=destination.parent, suffix='.tmp', delete=False) as stream:
            temp = Path(stream.name)
            stream.write(data)
        if disk_revision(destination) != stamp:
            raise ValueError('The destination changed during the export. Choose it again.')
        temp.replace(destination)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)
