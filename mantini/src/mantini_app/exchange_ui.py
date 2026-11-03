"""Bonobo-style library exchange dialogs, kept out of the main editor panels."""
from dataclasses import replace
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QDialogButtonBox,
    QFileDialog, QFormLayout, QLabel, QLineEdit, QTreeWidget,
    QTreeWidgetItem, QVBoxLayout)

from mantini_core import mantini_exchange as xml, mantini_settings
from . import exchange
from .widgets import button, row


class WriteDialog(QDialog):
    def __init__(self, window, title, base, files, *, source=None, expected=None):
        super().__init__(window)
        self.window, self.base, self.files = window, Path(base), files
        self.source, self.expected = source, expected
        self.writing = False
        self.backup = None
        self.setWindowTitle(title)
        self.resize(700, 420)
        layout = QVBoxLayout(self)
        form = QFormLayout()
        destination = QLineEdit(str(base))
        destination.setReadOnly(True)
        destination.setToolTip('Bundle root. Task sets, point sets and squads are written to their own subfolders. Keep those folders together when sharing XML. Bonobo ignores Foundry-only metadata; relative object frames require Foundry.')
        form.addRow('Destination:', destination)
        if source:
            original = QLineEdit(str(source))
            original.setReadOnly(True)
            original.setToolTip('Move this saved XML file after copying its dependencies. Source dependencies remain in place. Unsaved editor changes are not included; save personal XML first to publish edited content.')
            form.addRow('Move saved file:', original)
        layout.addLayout(form)
        listing = QTreeWidget()
        listing.setHeaderLabels(['XML file', 'Action'])
        listing.setRootIsDecorated(False)
        self.conflicts = False
        for relative, data in sorted(files.items()):
            target = xml.checked(self.base / relative)
            old = xml.read_bytes(target) if target.exists() else None
            conflict = old is not None and old != data
            self.conflicts |= conflict
            item = QTreeWidgetItem([relative, 'Replace (backup)' if conflict else 'Unchanged' if old == data else 'Create'])
            item.setToolTip(0, str(target))
            listing.addTopLevelItem(item)
        listing.setColumnWidth(0, 460)
        layout.addWidget(listing)
        self.overwrite = QCheckBox('Replace Matching Files')
        self.overwrite.setToolTip('Back up and replace different files with the same names, including shared point sets and squads. Existing files are preserved unless enabled. Read-only source-control files must be checked out manually.')
        layout.addWidget(self.overwrite)
        self.status = QLabel()
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setText(title)
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        self.overwrite.toggled.connect(self.update_ready)
        layout.addWidget(self.buttons)
        self.update_ready()
        if source and window.file_path and Path(window.file_path).absolute() == Path(source).absolute() and not window.undo.isClean():
            self.status.setText('Moving the saved version. Unsaved editor changes stay in the editor; save Personal XML to include them.')

    def update_ready(self):
        allowed = not self.conflicts or self.overwrite.isChecked()
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setEnabled(allowed and not self.writing)
        self.status.setText('Enable Replace Matching Files to replace the listed conflicts.' if not allowed else '')

    def accept(self):
        if self.writing or self.conflicts and not self.overwrite.isChecked():
            return
        self.writing = True
        self.buttons.setEnabled(False)
        self.overwrite.setEnabled(False)
        self.status.setText('Writing XML…')
        overwrite = self.overwrite.isChecked()
        def finish(backup, error):
            self.writing = False
            self.buttons.setEnabled(True)
            self.overwrite.setEnabled(True)
            if error:
                self.status.setText(str(error))
                return
            self.backup = backup
            super(WriteDialog, self).accept()
        self.window.work.submit(lambda: xml.write_files(self.base, self.files, overwrite=overwrite,
            remove=self.source, expected=self.expected), finish)

    def reject(self):
        if not self.writing:
            super().reject()


def write_editor(window, kind='TASKS', personal=False):
    window.flush_editor()
    project, item, setup = window.project, window.item, dict(window.setup)
    if personal and not project:
        window.error('Select a project before saving personal XML.')
        return
    selected = ''
    if kind != 'TASKS':
        selection = getattr(window, 'squads_tree' if kind == 'SQUADS' else 'points_tree').currentItem()
        selected = selection.text(0) if selection else ''
    if personal:
        try:
            base = dict(xml.roots(project.root))['PERSONAL']
        except (OSError, ValueError) as exc:
            window.error(exc)
            return
    else:
        folder = QFileDialog.getExistingDirectory(window, 'Export XML Bundle', window.library_directory())
        if not folder:
            return
        base = Path(folder)
    window.status.setText('Preparing XML and referenced resources…')
    def finish(files, error):
        if project != window.project or window._closing:
            return
        if error:
            window.error(error)
            return
        try:
            dialog = WriteDialog(window, 'Save Personal XML' if personal else 'Export XML', base, files)
            if not dialog.exec():
                return
            primary = base / ('task_sets/' + xml.filename(item.name)) if kind == 'TASKS' else None
            window.refresh_library(select_path=primary)
            window.status.setText(f'{len(files)} XML files written to {base}')
            window.status.setToolTip('Backup: ' + str(dialog.backup) if dialog.backup else '')
        except (OSError, ValueError) as exc:
            window.error(exc)
    window.work.submit(lambda: exchange.editor_files(project, item, setup, kind, selected), finish)


def transfer(window, entry, destination, parent=None):
    project = window.project
    if not project or not entry:
        window.error('Select a saved personal/shared Bonobo XML file. Use Save Personal XML for a new or edited job.')
        return False
    try:
        base, files, expected = exchange.prepare_transfer(project, entry, destination)
        title = 'Publish' if destination == 'SHARED' else 'Unpublish'
        dialog = WriteDialog(window, title, base, files, source=entry.path, expected=expected)
        if parent:
            dialog.setParent(parent, dialog.windowFlags())
        if not dialog.exec():
            return False
        target = base / xml.KINDS[entry.kind][0] / xml.filename(entry.name)
        if window.file_path and Path(window.file_path).absolute() == entry.path:
            window.file_path = target
            window.item = replace(window.item, source=str(target))
        window.refresh_library(select_path=target)
        window.status.setText(f'{"Published" if destination == "SHARED" else "Unpublished"} {entry.name}')
        window.status.setToolTip('Backup: ' + str(dialog.backup) if dialog.backup else '')
        return True
    except (OSError, ValueError) as exc:
        window.error(exc)
        return False


class LibraryDialog(QDialog):
    def __init__(self, window, kind='TASKS'):
        super().__init__(window)
        self.window, self.project = window, window.project
        self.active = True
        self.generation = 0
        self.finished.connect(lambda _: setattr(self, 'active', False))
        self.setWindowTitle('Bonobo Libraries')
        self.resize(760, 510)
        layout = QVBoxLayout(self)
        self.kind = QComboBox()
        for key, label in [('TASKS', 'Task Sets'), ('SQUADS', 'Squads'), ('POINTS', 'Point Sets')]:
            self.kind.addItem(label, key)
        self.kind.setCurrentIndex(self.kind.findData(kind))
        self.kind.setToolTip('Browse saved Bonobo XML in personal, shared and subscribed group libraries.')
        self.search = QLineEdit()
        self.search.setPlaceholderText('Filter library…')
        layout.addWidget(row(self.kind, self.search, button('Refresh', self.refresh, 'Reload saved XML from this project.')))
        self.listing = QTreeWidget()
        self.listing.setHeaderLabels(['Name', 'Library'])
        self.listing.setRootIsDecorated(False)
        self.listing.setColumnWidth(0, 490)
        self.listing.setToolTip('Publish/Unpublish moves the selected saved XML. Group entries can be loaded; group membership and source control are managed outside Mantini.')
        layout.addWidget(self.listing)
        self.replace = QCheckBox('Replace Matching Definitions')
        self.replace.setToolTip('When loading squads or point sets, replace matching editor definitions and required parent squads. Task sets use the normal unsaved-changes prompt.')
        layout.addWidget(self.replace)
        self.load_button = button('Load Selected', self.load_selected, 'Load this task set, or merge the selected definitions and required parent squads into the editor.')
        self.publish = button('Publish', lambda: self.move('SHARED'), 'Move a saved personal file into the shared library, copying its dependencies.')
        self.unpublish = button('Unpublish', lambda: self.move('PERSONAL'), 'Move a saved shared file back into your personal library. Shared dependencies remain available to other jobs.')
        layout.addWidget(row(self.load_button, self.publish, self.unpublish))
        self.status = QLabel()
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        close = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        close.rejected.connect(self.reject)
        layout.addWidget(close)
        self.kind.currentIndexChanged.connect(self.refresh)
        self.search.textChanged.connect(self.filter)
        self.listing.currentItemChanged.connect(self.selection_changed)
        self.listing.itemDoubleClicked.connect(lambda *_: self.load_selected())
        self.refresh()

    def selected(self):
        item = self.listing.currentItem()
        return item.data(0, Qt.ItemDataRole.UserRole) if item else None

    def selection_changed(self, *_):
        entry = self.selected()
        self.load_button.setEnabled(entry is not None)
        self.publish.setEnabled(entry is not None and entry.scope == 'PERSONAL')
        self.unpublish.setEnabled(entry is not None and entry.scope == 'SHARED')
        self.replace.setEnabled(self.kind.currentData() != 'TASKS')

    def filter(self, *_):
        query = self.search.text().casefold()
        for index in range(self.listing.topLevelItemCount()):
            item = self.listing.topLevelItem(index)
            item.setHidden(query not in (item.text(0) + ' ' + item.text(1)).casefold())

    def refresh(self, *_):
        self.generation += 1
        generation, kind = self.generation, self.kind.currentData()
        self.listing.clear()
        self.selection_changed()
        self.status.setText('Reading library…')
        def finish(result, error):
            if not self.active or generation != self.generation:
                return
            if error:
                self.status.setText(str(error))
                return
            entries, errors = result
            for entry in entries:
                item = QTreeWidgetItem([entry.name, entry.scope.title() if entry.scope in {'PERSONAL', 'SHARED'} else entry.scope])
                item.setData(0, Qt.ItemDataRole.UserRole, entry)
                item.setToolTip(0, str(entry.path))
                self.listing.addTopLevelItem(item)
            self.status.setText(f'{len(entries)} files · {len(errors)} unreadable')
            self.status.setToolTip('\n'.join(errors))
            self.filter()
        self.window.work.submit(lambda: xml.catalog(self.project.root, kind), finish)

    def move(self, destination):
        if transfer(self.window, self.selected(), destination, self):
            self.refresh()

    def load_selected(self):
        entry = self.selected()
        if not entry:
            return
        if entry.kind == 'TASKS':
            if self.window.open_path(entry.path):
                self.accept()
            return
        try:
            item = exchange.import_definitions(self.window.item, entry.path, entry.kind, overwrite=self.replace.isChecked())
            self.window.change('Load library definitions', points=item.points, squads=item.squads)
            self.window.set_mode('advanced')
            self.window.tabs.setCurrentIndex(3 if entry.kind == 'SQUADS' else 4)
            self.accept()
        except (OSError, ValueError) as exc:
            self.status.setText(str(exc))


class SettingsImportDialog(QDialog):
    def __init__(self, window, path, settings):
        super().__init__(window)
        self.window, self.project, self.settings = window, window.project, settings
        self.writing = False
        self.setWindowTitle('Import Mantini Settings')
        self.resize(700, 500)
        layout = QVBoxLayout(self)
        source = QLineEdit(str(path))
        source.setReadOnly(True)
        source.setToolTip('Read Mantini2 m2settings.xml or Bonobo MantiniPlugin.dat as data. Task scripts, external commands and game actions are never executed by import.')
        layout.addWidget(source)
        listing = QTreeWidget()
        listing.setHeaderLabels(['Setting', 'Incoming value'])
        listing.setRootIsDecorated(False)
        listing.setColumnWidth(0, 180)
        for key, value in settings.selections.items():
            listing.addTopLevelItem(QTreeWidgetItem([key.replace('_', ' ').title(), value]))
        for scenario, value in settings.origins.items():
            listing.addTopLevelItem(QTreeWidgetItem(['Map Origin: ' + scenario, f'{value[0]:g}, {value[1]:g}']))
        for key in ('scenario', 'camera', 'action'):
            value = getattr(settings, key)
            if value:
                listing.addTopLevelItem(QTreeWidgetItem([key.title(), value]))
        layout.addWidget(listing)
        self.selections = QCheckBox('Character, Weapons & Vehicle')
        self.selections.setChecked(bool(settings.selections))
        self.selections.setEnabled(bool(settings.selections))
        self.selections.setToolTip('Import actor/weapon/vehicle paths and variants into User Squad setup. Mantini2 display names must match one tag in the selected project. Disable this if names are ambiguous, then choose tags manually.')
        self.origins = QCheckBox('Map Origin Profiles')
        self.origins.setChecked(bool(settings.origins))
        self.origins.setEnabled(bool(settings.origins))
        self.origins.setToolTip('Merge per-scenario XY offsets into this project’s map-origin profiles. They apply to manual points and squad starts on the next preview/job; existing origins are preserved by default.')
        self.replace_origins = QCheckBox('Replace Existing Map Origins')
        self.replace_origins.setEnabled(self.origins.isChecked())
        self.replace_origins.setToolTip('Back up and replace existing origin profiles for matching scenarios.')
        self.origins.toggled.connect(self.replace_origins.setEnabled)
        self.view = QCheckBox('Mantini2 Camera, Action & Scenario')
        self.view.setEnabled(bool(settings.camera or settings.action or settings.scenario))
        self.view.setToolTip('Change editor selections only. A selected camera is not applied until you choose it in Game / Debug. The selected scenario is not loaded until you use Load Map.')
        for check in (self.selections, self.origins, self.replace_origins, self.view):
            layout.addWidget(check)
        self.status = QLabel()
        self.status.setWordWrap(True)
        self.status.setToolTip('\n'.join(settings.notes))
        layout.addWidget(self.status)
        self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setText('Import')
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)

    def accept(self):
        if self.writing:
            return
        if self.window.project != self.project:
            self.status.setText('Project changed; reopen settings import.')
            return
        selections, origins, overwrite, view = (c.isChecked() for c in (self.selections, self.origins, self.replace_origins, self.view))
        if not any((selections, origins, view)):
            self.status.setText('Choose at least one settings group to import.')
            return
        self.writing = True
        self.buttons.setEnabled(False)
        self.status.setText('Resolving imported settings…')
        def work():
            values, scenario = exchange.prepare_settings(self.project, self.settings, selections=selections, view=view)
            # Resolve and validate everything before committing the origin file.
            count = mantini_settings.merge_origins(self.project.root, self.settings.origins, overwrite=overwrite) if origins else 0
            return values, scenario, count
        def finish(result, error):
            self.writing = False
            self.buttons.setEnabled(True)
            if error:
                self.status.setText(str(error))
                return
            values, scenario, count = result
            window = self.window
            if values:
                window.setup.update(values)
                window._metadata_generation += 1
                window.character_info = None
                window.simple.metadata()
                window.debug.metadata()
                window.animations.clear()
                for combo in window.setup_fields['variant']:
                    combo.clear()
                window.render_setup()
            if view:
                if scenario:
                    window.change('Import settings scenario', scenario=scenario)
                if self.settings.camera:
                    window.camera_choice = self.settings.camera
                    window.debug.edit('camera', self.settings.camera)
                    for combo in window.camera_widgets:
                        combo.setCurrentIndex(combo.findData(self.settings.camera))
                if self.settings.action:
                    window.set_mode('advanced')
                    window.tabs.setCurrentIndex(0 if self.settings.action == 'ANIMATION' else 1)
            window.status.setText(f'Imported {len(values)} selections and {count} map origins')
            window.status.setToolTip('\n'.join(self.settings.notes))
            super(SettingsImportDialog, self).accept()
        self.window.work.submit(work, finish)

    def reject(self):
        if not self.writing:
            super().reject()


def import_settings(window):
    if not window.project:
        window.error('Select a project before importing Mantini settings.')
        return
    if window.live.state.running or any(action in {'run', 'preview'} for _, _, action in window.live_actions):
        window.error('Stop the current task set before importing Mantini settings.')
        return
    initial = Path(window.project.root) / 'prefs/Foundation'
    path, _ = QFileDialog.getOpenFileName(window, 'Import Mantini Settings', str(initial), 'Mantini settings (*.dat *.xml)')
    if not path:
        return
    try:
        settings = mantini_settings.read(path)
        SettingsImportDialog(window, path, settings).exec()
    except (OSError, ValueError) as exc:
        window.error(exc)
