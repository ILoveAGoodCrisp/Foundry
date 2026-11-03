"""Opt-in packaged-app check: real widgets, native tags, preset round trips.

Never opens a game process or writes to a kit. Reports and temporary presets go
only under the explicitly requested report directory.
"""
from dataclasses import replace
import importlib
import json
from pathlib import Path
import pkgutil
import sys
import time
import traceback

from PySide6.QtCore import QTimer

from mantini_core import mantini_tasks as tasks, remote_mantini
from . import document


def run(app, window, report):
    started = time.monotonic()
    report.parent.mkdir(parents=True, exist_ok=True)

    def check():
        if window.work.callbacks:
            if time.monotonic() - started > 60:
                finish({'ok': False, 'error': 'Background library load timed out'})
            else:
                QTimer.singleShot(50, check)
            return
        try:
            imported = []
            for name in ('mantini_core', 'foundry_runtime'):
                module = importlib.import_module(name)
                for info in pkgutil.walk_packages(module.__path__, name + '.'):
                    importlib.import_module(info.name)
                    imported.append(info.name)
            assert not any(name in sys.modules for name in ('bpy', 'gpu', 'blf', 'mathutils', 'io_scene_foundry'))
            # A real imported preset retains tasks, squads, points and opaque XML.
            preset = window.library_rows[0][1] if window.library_rows else document.new_document()
            target = report.parent / 'roundtrip.json'
            document.save_file(target, preset)
            restored = tasks.read(target)
            assert replace(restored, source='') == replace(preset, source='')
            window.item = preset
            window.render()
            before = window.item
            window.append_task(tasks.Task('WAIT', ticks=77))
            assert window.item.tasks[-1].ticks == 77
            window.undo.undo()
            assert window.item == before
            window.undo.redo()
            assert window.item.tasks[-1].ticks == 77
            window.undo.clear()
            window.item = preset
            window.render()
            screenshots = []
            for mode in ('simple', 'advanced'):
                for theme in ('light', 'dark'):
                    window.set_mode(mode)
                    window.set_theme(theme)
                    app.processEvents()
                    path = report.parent / f'{mode}-{theme}.png'
                    assert window.grab().save(str(path))
                    screenshots.append(str(path))
            native = importlib.import_module('blam_tags')
            info = {'module': native.__file__}
            if window.project:
                character = window.project.tags_root / 'objects/characters/marine/ai/trooper.character'
                if window.project.game == 'reach' and character.is_file():
                    metadata = remote_mantini.read_character(window.project.tags_root,
                        'objects/characters/marine/ai/trooper.character', game='reach')
                    info.update(animations=len(metadata.animations), variants=len(metadata.variants))
                    assert metadata.animations
            finish({'ok': True, 'frozen': bool(getattr(sys, 'frozen', False)), 'modules': len(imported),
                    'library_presets': len(window.library_rows), 'library_errors': window.library_errors,
                    'native_tags': info, 'screenshots': screenshots,
                    'checks': ['no Blender imports', 'legacy round trip', 'task edit / undo / redo', 'four theme/view renders']})
        except Exception:
            finish({'ok': False, 'error': traceback.format_exc()})

    def finish(result):
        report.write_text(json.dumps(result, indent=2) + '\n', encoding='utf-8')
        window.undo.clear()
        window.work.close()
        # Persist through the real close handler; isolated settings are supplied
        # by __main__, so these checks never change the user's preferences.
        app.setQuitOnLastWindowClosed(False)
        window.close()
        def closed():
            if window.isVisible():
                QTimer.singleShot(50, closed)
            else:
                app.exit(0 if result['ok'] else 1)
        closed()

    check()
