"""Owned Reach Sapien compiler jobs. No Blender API calls on workers."""
from concurrent.futures import CancelledError
from contextlib import contextmanager
from dataclasses import dataclass, field
from os.path import samestat
from pathlib import Path
import re
import time
from uuid import uuid4

from . import sapien_editor, reach_remote
from ..tags import scenario_compilation as tags


@dataclass(frozen=True)
class Diagnostic:
    severity: str
    message: str
    path: str = ''
    line: int = 0
    generated: str = ''


@dataclass
class Result:
    snapshot: tags.Snapshot
    output: str
    diagnostics: tuple
    compiled: bytes | None = None
    saved: bool = False
    generated: dict = field(default_factory=dict)
    applied: bool = False
    live_session: object = None
    live_context: tuple | None = None
    save_error: str = ''

    @property
    def success(self):return self.compiled is not None or self.applied


def diagnostics(text, sources, generated=()):
    by_name = {}
    for path in sources:
        by_name.setdefault(path.stem.casefold(), []).append(str(path))
    result = []
    for line in text.splitlines():
        if not line.strip():continue
        match = re.match(r'^\[(.+) line (\d+)\]\s*(.*)', line)
        if match:
            name, number, message = match.groups()
            stem = Path(name.replace('\\', '/')).stem.casefold()
            matches = by_name.get(stem, ())
            generated_name = next((n for n in generated if Path(n).stem.casefold() == stem), '')
            result.append(Diagnostic('ERROR', message, matches[0] if len(matches) == 1 else '', int(number), generated_name))
        else:
            severity = 'WARNING' if 'warning' in line.casefold() else 'INFO' if 'successfully compiled' in line.casefold() else 'ERROR'
            result.append(Diagnostic(severity, line))
    return tuple(result)


def compiler_sources(snapshot, *, include_automatic=False):
    """One input per native script filename, including linked external sources."""
    automatic = (snapshot.root.parent / 'data/globals/global_scripts.hsc').resolve()
    names = {}
    for group in (snapshot.sources, snapshot.resources):
        for source, data in group.items():
            if source == automatic and not include_automatic:
                continue
            name = source.name.casefold()
            if name not in names:
                names[name] = source, data
                continue
            other, old_data = names[name]
            if other == source:
                continue
            if (source in snapshot.sources and other in snapshot.sources) or data != old_data:
                raise ValueError(f'Two script sources share the name {source.name}. Use distinct filenames before compiling.')
    return tuple(names.values())


@contextmanager
def include_linked_sources(snapshot, folder, generated_names):
    """Expose linked script text to Sapien's local-folder compiler temporarily."""
    copies = [(folder / source.name, data) for source, data in compiler_sources(snapshot)
              if source not in snapshot.sources]
    if not copies:
        yield
        return
    if folder.resolve() != folder or not folder.is_relative_to(snapshot.root.parent / 'data'):
        raise ValueError('Live compilation needs a local scripts folder to include linked sources.')
    generated_names = {name.casefold() for name in generated_names}
    for path, _ in copies:
        if path.name.casefold() in generated_names or path.resolve() != path:
            raise ValueError(f'{path.name} conflicts with a generated or linked compiler input.')
    owned = []
    failure = None
    try:
        for path, data in copies:
            with path.open('xb') as stream:
                owned.append((path, path.stat(), data))
                stream.write(data)
        yield
    except BaseException as exc:
        failure = exc
        raise
    finally:
        changed = []
        for path, original, data in owned:
            try:
                actual = path.stat()
                if path.resolve() != path or not samestat(actual, original) or path.read_bytes() != data:
                    changed.append(path.name)
                else:
                    path.unlink()
            except FileNotFoundError:
                continue
            except OSError:
                changed.append(path.name)
        if changed:
            names = ', '.join(changed)
            message = f'Temporary compiler inputs could not be removed safely and were kept: {names}'
            if failure is not None:
                failure.add_note(message)
            else:
                raise ValueError(message)


def compile(snapshot, executable, cancel, progress=lambda text: None, *, timeout=180):
    """Compile and native-save a private copy; never native-save the author tag.

    Used when there is no Sapien Live View; an active owned Sapien session uses
    compile_live instead. Ordinary Sapien sessions are not touched. All scratch
    writes and cleanup stay under two unique owned folders.
    """
    from .reach_remote_patch import Image
    from . import game_runtime_patches as background
    image = Image(Path(executable).read_bytes())
    if image.build.sha256 != sapien_editor.SHA256 or image.profile.tool != 'sapien':
        raise ValueError('This Reach Sapien executable has no verified compiler support')
    snapshot.check()
    project = snapshot.root.parent
    relative = snapshot.path.relative_to(snapshot.root)
    name = '__foundry_compile_' + uuid4().hex
    tag_dir = snapshot.path.parent / name
    data_dir = project / 'data' / relative.parent / name
    for folder in (tag_dir, data_dir):
        if folder.resolve() != folder.absolute() or not folder.resolve().is_relative_to(project.resolve()):
            raise ValueError('The compiler scratch folder is linked outside this project')
    target = tag_dir / snapshot.path.name
    scripts = data_dir / 'scripts'
    owned_folders = []
    session = None
    deadline = time.monotonic() + timeout

    def checkpoint():
        if cancel.is_set():raise CancelledError('Script compilation cancelled; scenario unchanged')
        if time.monotonic() >= deadline:raise TimeoutError('Sapien script compilation timed out; scenario unchanged')

    try:
        checkpoint()
        tag_dir.mkdir();owned_folders.append(tag_dir)
        data_dir.mkdir();owned_folders.append(data_dir);scripts.mkdir()
        target.write_bytes(snapshot.data)
        for source, data in compiler_sources(snapshot):
            path = scripts / source.name
            path.write_bytes(data)
        progress('Loading Sapien compiler…')
        session = reach_remote.launch([str(executable), str(target)], project, game='reach',
            start_hidden=True, close_with_parent=True, script_compiler=True,
            memory_patches=background.background_patch_records(executable, 'reach', 'sapien'))
        session.live_view = True
        wanted = target.relative_to(snapshot.root).with_suffix('').as_posix().casefold()
        while True:
            checkpoint()
            info = session.info()
            if info.state in {'exited', 'closed', 'error'}:raise RuntimeError('Sapien could not open the compiler scenario: ' + info.detail)
            try:
                if info.state == 'connected' and session.process.model_context()[0].replace('\\', '/').casefold() == wanted:
                    # Wait for menu construction, not just engine map readiness.
                    if sapien_editor.output_control(session) is not None:break
            except (ValueError, OSError):pass
            cancel.wait(.1)
        # Prevent startup scripts from changing the compilation snapshot.
        session.execute('(set run_game_scripts false)', timeout=10)
        checkpoint()
        progress('Compiling saved scenario scripts…')
        sapien_editor.clear_output(session)
        output = sapien_editor.editor_command(session, 'COMPILE', timeout_ms=max(1, int((deadline-time.monotonic())*1000)))
        checkpoint()
        if output is None:raise ValueError('Sapien returned no readable compiler diagnostics')
        generated = {p.name: p.read_bytes() for p in scripts.glob('*.hsc')
                     if p.stem.endswith(('_fragments', '_performances', '_performan'))}
        rows = diagnostics(output, dict(compiler_sources(snapshot, include_automatic=True)), generated)
        if any(d.severity == 'ERROR' for d in rows):return Result(snapshot, output, rows, generated=generated)
        # An empty, freshly cleared native diagnostic pane plus acknowledged
        # command is necessary; persisted compiler payload validation below is
        # also required before we report success or offer Save Compiled Scripts.
        progress('Checking compiled scripts…')
        sapien_editor.editor_command(session, 'SAVE', timeout_ms=max(1, int((deadline-time.monotonic())*1000)))
        checkpoint()
        compiled = target.read_bytes()
        tags.merge(snapshot, compiled)
        return Result(snapshot, output, rows, compiled, generated=generated)
    finally:
        if session:
            process = session.process
            if process.h:
                api = process.api
                current = api.GetCurrentProcess()
                handle = api.DuplicateHandle(current, process.h, current, 0, False, 2)
                try:
                    if api.WaitForSingleObject(handle, 0) == 258:api.TerminateProcess(handle, 0)
                    api.WaitForSingleObject(handle, 3000)
                finally:api.CloseHandle(handle)
            session.close()
        # Native Save can create a scenario backup and generated HSC files.
        # Remove only files inside our fresh, non-junction scratch folders.
        for folder in owned_folders:
            if folder.is_dir() and folder.resolve() == folder.absolute() and folder.resolve().is_relative_to(project.resolve()):
                for path in sorted(folder.rglob('*'), key=lambda p: len(p.parts), reverse=True):
                    if path.resolve().is_relative_to(folder.resolve()) and not path.is_symlink():
                        if path.is_dir():path.rmdir()
                        else:path.unlink()
                folder.rmdir()


def compile_live(snapshot, session, cancel, client, deadline, progress=lambda text: None):
    """Use native compilation in the owned editor; recover cached code on failure.

    Invoke on the session worker. No native Save, map reload, process replacement
    or scene reimport is involved. Native compilation restarts script execution.
    """
    from hashlib import sha256
    from .sapien_live_scripts import CompiledMemory, Backup, UnsavedReferences, refresh_bindings
    from . import sapien_sync_native as native
    if not sapien_editor.supported(session) or not getattr(session,'live_view',False):
        raise ValueError('Live compilation requires a verified Foundry-owned Sapien Live View')
    native.require_ready(session.process)
    memory=CompiledMemory(session)
    wanted=snapshot.path.relative_to(snapshot.root).with_suffix('').as_posix().casefold()
    if memory.expected[1][0].replace('\\','/').casefold()!=wanted:raise ValueError('Sapien has a different scenario open')
    snapshot.check()
    if cancel.is_set():raise CancelledError()
    folder=snapshot.root.parent/'data'/snapshot.path.relative_to(snapshot.root).parent/'scripts'
    generated_names={snapshot.path.stem+'_fragments.hsc',snapshot.path.stem+'_performances.hsc',
                     (snapshot.path.stem+'_performances')[:31]+'.hsc'}
    backup=Backup(memory,deadline)
    prior=None;attempted=False;restored=False
    preserve=session.process.sapien_sync_callback+native.SCRIPT_PRESERVE_AI
    try:
        prior=client.request('(begin run_game_scripts)',max(.001,deadline-time.monotonic())).raw_value
        client.request('(set run_game_scripts false)',max(.001,deadline-time.monotonic()))
        if cancel.is_set():raise CancelledError()
        session.process.write(preserve,b'\x01\0\0\0')
        progress('Compiling in running Sapien…')
        sapien_editor.clear_output(session)
        with include_linked_sources(snapshot, folder, generated_names):
            attempted=True
            output=sapien_editor.editor_command(session,'COMPILE',timeout_ms=max(1,int((deadline-time.monotonic())*1000)))
        memory.check()
        if output is None:raise ValueError('Sapien returned no readable compiler diagnostics')
        generated={p.name:p.read_bytes() for p in folder.glob('*.hsc') if p.name in generated_names}
        # Sapien deliberately writes generated fragments/performance sources.
        # Acknowledge only those writes; every authored source remains guarded.
        for name,data in generated.items():
            path=(folder/name).resolve()
            snapshot.sources[path]=data;snapshot.inputs[path]=sha256(data).hexdigest()
        snapshot.check()
        rows=diagnostics(output,dict(compiler_sources(snapshot, include_automatic=True)),generated)
        if cancel.is_set():raise CancelledError()
        failed = any(row.severity == 'ERROR' for row in rows)
        compiled = None
        save_error = ''
        if not failed:
            progress('Reading compiled scripts from Sapien…')
            try:
                compiled=memory.export(snapshot)
                tags.merge(snapshot,compiled)
            except UnsavedReferences as exc:
                save_error = str(exc)
                compiled = None
            except (ValueError, KeyError) as exc:
                # A projection mismatch can leave valid scripts in the live VM.
                # A readback or validation error requires recovery before approval.
                failed = True
                message = str(exc) if isinstance(exc, tags.InvalidCompilation) else f'Could not verify Sapien compiler output: {exc}'
                rows += (Diagnostic('ERROR', message),)
                output = '\n'.join(filter(None, (output.rstrip(), message)))
                compiled = None
        if failed:
            progress('Restoring previous working scripts…')
            backup.restore(deadline);restored=True
            refresh_bindings(session,None)
            return Result(snapshot,output,rows,generated=generated,live_session=session,live_context=memory.expected)
        refresh_bindings(session,compiled)
        metadata=None
        if compiled is not None:
            from ..tags.backend import read_only_tags
            from ..tags.scenario import ScenarioDocument
            from ..tags.scenario_objective_edits import snapshot as objective_snapshot
            with read_only_tags(),ScenarioDocument(snapshot.path,tags_root=snapshot.root,game='reach',must_exist=True) as document:
                document._tag=document.api.TagFile.read_from_bytes(compiled)
                metadata=(memory.expected,objective_snapshot(document))
        if cancel.is_set():raise CancelledError()
        backup.close(deadline)
        if metadata is not None:session.sapien_compilation_metadata=metadata
        return Result(snapshot,output,rows,compiled,generated=generated,applied=True,
                      live_session=session,live_context=memory.expected,save_error=save_error)
    except BaseException as exc:
        if attempted and isinstance(exc,TimeoutError):
            # WM_COMMAND acknowledgement can time out while compilation still
            # runs. No rollback, replay or allocation cleanup is safe then.
            session.process.sapien_sync_uncertain=True;backup.active=False
        if attempted and not restored and backup.active and not getattr(session.process,'sapien_sync_uncertain',False):
            progress('Restoring previous working scripts…')
            backup.restore(max(deadline,time.monotonic()+10));restored=True
            refresh_bindings(session,None)
        raise
    finally:
        if backup.active:backup.close(max(deadline,time.monotonic()+5))
        if not getattr(session.process,'sapien_sync_uncertain',False):session.process.write(preserve,bytes(4))
        if prior is not None and session.info().state=='connected' and not getattr(session.process,'sapien_sync_uncertain',False):
            memory.check()
            client.request('(set run_game_scripts '+('true' if prior else 'false')+')',max(.001,deadline-time.monotonic()))
