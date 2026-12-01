"""Saved task-set playlists in Bonobo's Job tab; a separate draft and history."""
from dataclasses import dataclass, replace
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QUndoCommand, QUndoStack
from PySide6.QtWidgets import (QCheckBox, QFileDialog, QLabel, QListWidget,
    QListWidgetItem, QMessageBox, QSpinBox, QVBoxLayout, QWidget)

from mantini_core import mantini_playlist as playlists, mantini_tasks as tasks
from .widgets import button, row


@dataclass(frozen=True)
class Draft:
    entries: tuple = ()
    loop: bool = False


class Edit(QUndoCommand):
    def __init__(self, panel, after, text):
        super().__init__(text)
        self.panel, self.before, self.after = panel, panel.draft, after
    def undo(self): self.panel.draft = self.before; self.panel.render()
    def redo(self): self.panel.draft = self.after; self.panel.render()


class PlaylistPanel(QWidget):
    def __init__(self, window, library):
        super().__init__()
        self.window, self.library = window, library
        self.draft, self.path = Draft(), None
        self.history = QUndoStack(self)
        self.rendering, self.edit_index, self.checking = False, -1, False
        self.last_playback = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(4, 0, 0, 0)
        self.title = QLabel('Playlist — Untitled')
        self.title.setWordWrap(True)
        self.title.setToolTip('Playlist entries reference saved XML/JSON task sets. Current unsaved task edits are not included. All entries use the current User Squad character and origin, while retaining their own squads, points and actor count.')
        layout.addWidget(self.title)
        self.list = QListWidget()
        self.list.setAlternatingRowColors(True)
        self.list.setToolTip('Ordered saved task sets. Each entry’s repeat count replaces its source loop/pass count; Loop Playlist repeats the full sequence. Changes during playback apply on the next run.')
        self.list.currentRowChanged.connect(self.select)
        self.list.itemDoubleClicked.connect(self.edit_source)
        layout.addWidget(self.list, 1)
        layout.addWidget(row(button('Add Selected', self.add_selected, 'Append the highlighted library preset without replacing the task editor.'),
            button('Add Files…', self.add_files, 'Append saved Mantini XML or JSON task sets, preserving the chosen order.')))
        layout.addWidget(row(button('Add Current', self.add_current, 'Append the current task editor’s saved file. Save its changes first.'),
            button('Edit Entry', self.edit_source, 'Open the selected source task set in Job Creator. Save there before running the playlist again.')))
        layout.addWidget(row(button('Up', lambda: self.move(-1), 'Move the selected entry earlier.'),
            button('Down', lambda: self.move(1), 'Move the selected entry later.'),
            button('Duplicate', self.duplicate, 'Append a copy of the selected entry after itself.'),
            button('Remove', self.remove, 'Remove this playlist entry; its source file is retained.')))
        self.repeat = QSpinBox()
        self.repeat.setRange(1, 100000)
        self.repeat.setToolTip('Number of passes for this entry. Repeated passes use the task set’s Loop Start and Reset Position rules.')
        self.repeat.editingFinished.connect(self.repeat_changed)
        self.loop = QCheckBox('Loop Playlist')
        self.loop.setToolTip('Repeat the full sequence until Stop Tasks. Each entry still uses its own repeat count. Saved with this playlist.')
        self.loop.clicked.connect(lambda value: self.change('Loop playlist', loop=value))
        layout.addWidget(row(QLabel('Entry Repeats:'), self.repeat, self.loop))
        self.undo_button = button('Undo', self.history.undo, 'Undo a playlist edit; task-set history is separate.')
        self.redo_button = button('Redo', self.history.redo, 'Redo a playlist edit.')
        layout.addWidget(row(self.undo_button, self.redo_button, button('Check Files', self.check_files, 'Read every referenced task set and check scenario requirements without launching or changing TagTest. Run Playlist performs full live preflight.')))
        layout.addWidget(row(button('New', self.new, 'Start an empty playlist, checking unsaved playlist edits.'),
            button('Open…', self.open, 'Open a Foundry playlist JSON; project-relative entry paths use the selected kit.'),
            button('Save', self.save, 'Save this playlist separately from its source task sets.'),
            button('Save As…', lambda: self.save(True), 'Save a separate playlist JSON copy.')))
        self.run_button = button('Run Playlist', self.run, 'Read and validate every saved entry, then play them in order in the loaded map. Every entry must match that map. Never loads another map or resumes automatically after a reconnect.')
        self.run_button.setProperty('run', True)
        layout.addWidget(row(self.run_button, window.live_button('Stop Tasks', lambda: window.live_action('stop'), 'Stop the active job or playlist, retaining the preview. Global Remove Preview deletes its owned actors.', 'stop')))
        self.status = QLabel('Add saved task sets to build a playlist.')
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.history.cleanChanged.connect(self.heading)
        self.history.canUndoChanged.connect(self.undo_button.setEnabled)
        self.history.canRedoChanged.connect(self.redo_button.setEnabled)
        self.render()

    def heading(self, *_):
        self.title.setText('Playlist — ' + (self.path.stem if self.path else 'Untitled') + ('' if self.history.isClean() else ' *'))

    def render(self):
        self.rendering = True
        index = self.list.currentRow()
        self.list.clear()
        for i, entry in enumerate(self.draft.entries):
            item = QListWidgetItem(f'{i+1:02d}  {Path(entry.path).stem}  × {entry.repeat}')
            item.setToolTip(entry.path)
            self.list.addItem(item)
        self.list.setCurrentRow(min(max(0, index), len(self.draft.entries)-1))
        self.edit_index = self.list.currentRow()
        self.repeat.setEnabled(self.edit_index >= 0)
        if self.edit_index >= 0: self.repeat.setValue(self.draft.entries[self.edit_index].repeat)
        self.loop.setChecked(self.draft.loop)
        self.rendering = False
        self.heading()
        self.undo_button.setEnabled(self.history.canUndo())
        self.redo_button.setEnabled(self.history.canRedo())

    def change(self, text, **values):
        if self.rendering: return
        after = replace(self.draft, **values)
        if len(after.entries) > playlists.MAX_ENTRIES:
            self.window.error(f'Use at most {playlists.MAX_ENTRIES} playlist entries.')
            return
        if after != self.draft: self.history.push(Edit(self, after, text))

    def select(self, index):
        if self.rendering: return
        self.repeat_changed()
        self.edit_index = index
        self.repeat.setEnabled(index >= 0)
        if 0 <= index < len(self.draft.entries): self.repeat.setValue(self.draft.entries[index].repeat)

    def repeat_changed(self):
        if self.rendering or not 0 <= self.edit_index < len(self.draft.entries): return
        entries = list(self.draft.entries)
        entries[self.edit_index] = replace(entries[self.edit_index], repeat=self.repeat.value())
        self.change('Entry repeats', entries=tuple(entries))

    def add_paths(self, paths):
        try:
            entries = []
            for path in paths:
                tasks.read(path)
                entries.append(playlists.Entry(str(Path(path).resolve())))
            self.change('Add entries', entries=(*self.draft.entries, *entries))
            if entries: self.list.setCurrentRow(len(self.draft.entries)-1)
        except Exception as exc: self.window.error(exc)

    def add_selected(self):
        selected = self.library.currentItem()
        if selected: self.add_paths((selected.data(Qt.ItemDataRole.UserRole),))
        else: self.status.setText('Select a saved task set in the library first.')

    def add_files(self):
        paths, _ = QFileDialog.getOpenFileNames(self, 'Add Playlist Entries', self.window.library_directory(), 'Mantini task sets (*.xml *.json)')
        if paths: self.add_paths(paths)

    def add_current(self):
        self.window.flush_editor()
        if self.window.file_path is None or not self.window.undo.isClean():
            self.window.error('Save the current task set before adding it to a playlist.')
            return
        self.add_paths((self.window.file_path,))

    def edit_source(self, *_):
        index = self.list.currentRow()
        if 0 <= index < len(self.draft.entries) and self.window.open_path(self.draft.entries[index].path):
            self.window.tabs.setCurrentIndex(2)

    def move(self, delta):
        index = self.list.currentRow(); target = index+delta
        if 0 <= index < len(self.draft.entries) and 0 <= target < len(self.draft.entries):
            entries = list(self.draft.entries)
            entries[index], entries[target] = entries[target], entries[index]
            self.change('Move entry', entries=tuple(entries)); self.list.setCurrentRow(target)

    def duplicate(self):
        index = self.list.currentRow()
        if index >= 0:
            entries = list(self.draft.entries); entries.insert(index+1, entries[index])
            self.change('Duplicate entry', entries=tuple(entries)); self.list.setCurrentRow(index+1)

    def remove(self):
        index = self.list.currentRow()
        if index >= 0:
            entries = list(self.draft.entries); entries.pop(index)
            self.change('Remove entry', entries=tuple(entries))

    def may_discard(self):
        self.window.flush_editor()
        if self.history.isClean(): return True
        answer = QMessageBox.question(self, 'Unsaved playlist', 'Save changes to this playlist?',
            QMessageBox.StandardButton.Save | QMessageBox.StandardButton.Discard | QMessageBox.StandardButton.Cancel)
        if answer == QMessageBox.StandardButton.Save: return self.save()
        return answer == QMessageBox.StandardButton.Discard

    def reset(self):
        self.draft, self.path = Draft(), None
        self.history.clear(); self.render()
        self.status.setText('Add saved task sets to build a playlist.')

    def new(self):
        if self.may_discard(): self.reset()

    def open(self):
        path, _ = QFileDialog.getOpenFileName(self, 'Open Playlist', self.window.library_directory(), 'Mantini playlist (*.json)')
        if path: self.open_path(path)

    def open_path(self, path):
        try:
            if not self.window.project: raise ValueError('Select a project before opening a playlist.')
            entries, loop = playlists.read(path, self.window.project.root, with_loop=True)
            if not self.may_discard(): return False
            self.draft, self.path = Draft(entries, loop), Path(path)
            self.history.clear(); self.render()
            self.status.setText(f'Loaded {len(entries)} entries. Check Files verifies their sources.')
            return True
        except Exception as exc:
            self.window.error(exc); return False

    def save_path(self, path):
        if not self.window.project: raise ValueError('Select a project before saving a playlist.')
        path = Path(path)
        if not path.suffix: path = path.with_suffix('.json')
        playlists.save(path, self.window.project.root, self.draft.entries, loop=self.draft.loop)
        self.path = path
        self.history.setClean(); self.heading()
        self.status.setText('Playlist saved.')

    def save(self, copy=False):
        self.window.flush_editor()
        path = self.path
        if copy or path is None:
            path, _ = QFileDialog.getSaveFileName(self, 'Save Playlist', str(path) if path else str(Path(self.window.library_directory())/'foundry/playlists/playlist.json'), 'Mantini playlist (*.json)')
            if not path: return False
        try:
            self.save_path(path); return True
        except Exception as exc:
            self.window.error(exc); return False

    def check_files(self):
        if self.checking: return
        self.window.flush_editor()
        draft, scenario = self.draft, self.window.item.scenario
        self.checking = True
        self.status.setText('Checking referenced files…')
        def check():
            playlists.validate(draft.entries)
            from mantini_core.mantini_spatial import scenario_key
            rows = []
            for index, entry in enumerate(draft.entries):
                try:
                    item = tasks.read(entry.path)
                    for required in (item.scenario, item.objective_scenario):
                        if required and scenario_key(required) != scenario_key(scenario):
                            raise ValueError('Requires map ' + required)
                    if any(t.kind == 'UNSUPPORTED' for t in item.tasks): raise ValueError('Contains unsupported legacy tasks')
                except Exception as exc: rows.append(f'{index+1}. {Path(entry.path).name}: {exc}')
            return rows
        def finished(errors, error):
            self.checking = False
            if self.window._closing or draft != self.draft: return
            self.status.setText(str(error) if error else '\n'.join(errors) if errors else f'{len(draft.entries)} files readable; scenario requirements match. Run checks live resources.')
        self.window.work.submit(check, finished)

    def run(self):
        self.window.flush_editor()
        self.window.live_action('run_playlist', self.window.project, dict(self.window.setup), self.draft.entries,
            self.draft.loop, callback=self.window.accept_character)

    def tick(self, state):
        self.run_button.setEnabled(self.window.project is not None and self.window.project.game == 'reach' and bool(self.draft.entries) and state.playback and state.ready and not state.running and not state.busy and not self.window.live_actions)
        playback = (state.playlist_index, state.playlist_cycle, state.status, state.running)
        if state.playlist_count and playback != self.last_playback:
            self.status.setText(f'Entry {state.playlist_index+1}/{state.playlist_count} · Playlist pass {state.playlist_cycle}\n' + state.status)
        self.last_playback = playback
