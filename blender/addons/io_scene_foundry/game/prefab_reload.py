"""Refresh the loaded BSP tags after a successful prefab export."""
import os
from pathlib import Path
import time

from . import reach_remote
from .remote_quick import loaded_scenario
from .reach_model import quote


def refresh_prefabs(project_path, tags_root, game, scenario, bsps):
    """Notify the native file watcher and queue reloads in connected tools."""
    root = Path(tags_root).resolve()
    paths = sorted(set(Path(path).resolve() for path in bsps))
    if not paths:
        return []
    # Atomic tag replacement is a rename. Some builds need a last-write
    # notification on the final filename to recognize the changed tag.
    for path in paths:
        try:
            os.utime(path, None)
        except OSError as exc:
            print(f'Warning: Could not notify the tag watcher for {path.name}: {exc}')

    # Halo 2 uses its file watcher and does not expose tag_reload_force.
    if game == 'halo2' or not scenario:
        return []

    target = (root / scenario).resolve().relative_to(root).as_posix().casefold()
    literals = [quote(path.relative_to(root).as_posix()).replace('/', '\\') for path in paths]
    commands = tuple(f'(tag_reload_force {literal})' for literal in literals)
    pending = []
    for info in reach_remote.sessions(project_path):
        if info.game != game or info.state != 'connected':
            continue
        try:
            session = reach_remote.get_session(info.pid, project_path=project_path)
            if session.process.image.profile.tool not in {'sapien', 'tag_test', 'sapien_play', 'tag_play'}:
                continue
            if loaded_scenario(root, session).casefold() != target:
                continue
            generation = info.connections

            def operation(client, deadline, session=session, generation=generation):
                for command in commands:
                    # A queued reload must not target a map or session that
                    # changed while Blender was exporting.
                    if (session.info().connections != generation
                            or loaded_scenario(root, session).casefold() != target):
                        return
                    client.request(command, max(.001, deadline - time.monotonic()))
                print(f'--- Requested prefab tag reload in {Path(session.executable).stem} ({session.pid})')

            future = session._submit_operation(operation, timeout=30.)

            def finished(result, pid=info.pid):
                if not result.cancelled():
                    try:
                        result.result()
                    except Exception as exc:
                        print(f'Warning: Prefabs were exported, but tool ({pid}) could not reload them: {exc}')

            future.add_done_callback(finished)
            pending.append((session, future))
        except (OSError, RuntimeError, ValueError) as exc:
            print(f'Warning: Could not queue a prefab reload for tool ({info.pid}): {exc}')
    return pending
