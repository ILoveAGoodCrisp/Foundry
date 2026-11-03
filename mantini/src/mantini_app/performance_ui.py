"""Reach scenario definitions and cast controls for the Performance tab."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDoubleSpinBox, QFileDialog,
    QFormLayout, QHBoxLayout, QLabel, QLineEdit, QListWidget, QMessageBox,
    QPlainTextEdit, QScrollArea, QSpinBox, QSplitter, QTabWidget, QVBoxLayout, QWidget)

from .performance import Editor
from .widgets import PathField, button, row


def clear(layout):
    while layout.count():
        item = layout.takeAt(0)
        if item.widget():
            item.widget().deleteLater()
        elif item.layout():
            clear(item.layout())


def set_blocked(widget, method, value):
    previous = widget.blockSignals(True)
    getattr(widget, method)(value)
    widget.blockSignals(previous)


class PerformancePanel(QWidget):
    def __init__(self, window):
        super().__init__(window)
        self.window = window
        self.editor = Editor()
        self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix='Mantini Performance')
        self.pending = None
        self.state = None
        self.project = None
        self.fields = []
        self.casts = {}
        self.cast_rows = []
        self.rendering = False
        self.finished = False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(5, 5, 5, 5)
        self.body = QWidget()
        body = QVBoxLayout(self.body)
        body.setContentsMargins(0, 0, 0, 0)
        self.scenario = PathField('Reach scenario to edit. Opening and editing do not write tags or load a game. Save Scenario writes the scenario and its resources with backups.', 'scenario', lambda: window.project)
        self.scenario.searchRequested.connect(lambda: window.search_tag(self.scenario, 'scenario'))
        body.addWidget(row(QLabel('Scenario:'), self.scenario, button('Open / Reload', self.open_scenario, 'Open the scenario from disk. Unsaved performance edits are checked before replacing the draft.')))
        self.save_button = button('Save Scenario', self.save, 'Write this draft to the scenario and its resources, after checking that the source files have not changed. Originals are backed up. Then Load Saved Scenario before playback.')
        self.copy_button = button('Save Copy…', self.save_copy, 'Write an embedded scenario to a new .scenario file inside this project. The original draft remains open. Split-resource scenario copies are not supported yet.')
        self.discard_button = button('Discard Changes', lambda: self.open_scenario(discard=True), 'Reload the opened scenario, discarding in-memory edits after confirmation.')
        body.addWidget(row(self.save_button, self.copy_button, self.discard_button))
        self.performance = QComboBox()
        self.performance.setToolTip('Choose the active performance for definition editing and casting. Reach matches cast actors to roles by character type.')
        self.performance.activated.connect(lambda index: self.call('navigate', ['thespian'], index))
        body.addWidget(row(QLabel('Performance:'), self.performance))
        self.pages = QTabWidget()
        self.pages.addTab(self.build_definition(), 'Definition')
        self.pages.addTab(self.build_cast(), 'Cast')
        body.addWidget(self.pages, 1)
        self.load_button = button('Load Saved Scenario', lambda: self.control('LOAD'), 'Launch Reach TagTest if needed, or reload this saved scenario. Required before casting or playback, and after saving changes.')
        self.recompile = button('Recompile Scripts', lambda: self.control('RECOMPILE'), 'Recompile scripts in the saved, loaded performance scenario. This does not save edits or reload the map.')
        body.addWidget(row(self.load_button, self.recompile))
        layout.addWidget(self.body, 1)
        self.status = QLabel('Open a Reach scenario to edit its performances.')
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.timer = QTimer(self)
        self.timer.setInterval(100)
        self.timer.timeout.connect(self.tick)
        self.timer.start()

    def build_definition(self):
        widget = QWidget()
        layout = QVBoxLayout(widget)
        self.breadcrumb = QLabel('Performances')
        self.breadcrumb.setWordWrap(True)
        layout.addWidget(self.breadcrumb)
        self.back = button('Back', self.go_back, 'Return to the containing list, applying edited fields first.')
        layout.addWidget(row(self.back,
            button('Performances', lambda: self.call('navigate', ['thespian'], self.state['active']), 'Return to the performance list.'),
            button('Map Point Sets', lambda: self.call('points'), 'Edit scenario scripting point sets and points. Existing indices are retained for compiled scripts.')))
        split = QSplitter()
        left = QWidget()
        ll = QVBoxLayout(left)
        ll.setContentsMargins(0, 0, 0, 0)
        self.rows = QListWidget()
        self.rows.setToolTip('Select a definition to edit its fields. Nested actor, line and action lists are available beneath the fields.')
        self.rows.currentRowChanged.connect(self.select_row)
        ll.addWidget(self.rows, 1)
        ll.addWidget(row(*(button(label, lambda _, a=action: self.call('edit', a), tip) for label, action, tip in (
            ('Add', 'ADD', 'Append a new definition.'), ('Duplicate', 'DUPLICATE', 'Duplicate all fields and nested records.'),
            ('Remove', 'DELETE', 'Remove this draft definition. Existing performance/point indices and referenced roles are protected.')))))
        ll.addWidget(row(button('Up', lambda: self.call('edit', 'UP'), 'Move this role, line or action earlier. Role references are remapped.'),
                        button('Down', lambda: self.call('edit', 'DOWN'), 'Move this role, line or action later. Role references are remapped.')))
        split.addWidget(left)
        right = QWidget()
        rl = QVBoxLayout(right)
        rl.setContentsMargins(0, 0, 0, 0)
        area = QScrollArea()
        area.setWidgetResizable(True)
        self.form_widget = QWidget()
        self.form = QFormLayout(self.form_widget)
        self.form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        area.setWidget(self.form_widget)
        rl.addWidget(area, 1)
        self.blocks = QVBoxLayout()
        rl.addLayout(self.blocks)
        rl.addWidget(button('Apply Fields', lambda: self.call('snapshot'), 'Apply the visible fields to the in-memory draft. Navigation and Save also apply them.'))
        split.addWidget(right)
        split.setSizes([240, 430])
        layout.addWidget(split, 1)
        return widget

    def build_cast(self):
        widget = QWidget()
        layout = QVBoxLayout(widget)
        split = QSplitter()
        self.roles = QListWidget()
        self.roles.setToolTip('Select a role to choose a preview actor or an existing scenario squad. Engine casting matches character types, not these list positions.')
        self.roles.currentRowChanged.connect(self.render_cast_role)
        split.addWidget(self.roles)
        fields = QWidget()
        form = QFormLayout(fields)
        self.use_scenario = QCheckBox('Use Scenario Squad')
        self.use_scenario.setToolTip('Use existing actors from a scenario squad when playing with the preview cast. Spawn that squad first. This does not create or erase it automatically.')
        self.use_scenario.toggled.connect(lambda value: self.cast_change('use_scenario', value))
        form.addRow(self.use_scenario)
        self.cast_squad = QComboBox()
        self.cast_squad.setToolTip('Saved scenario squad used for this role. Reach assigns its actors by character type.')
        self.cast_squad.activated.connect(lambda _: self.cast_change('squad', self.cast_squad.currentText()))
        form.addRow('Squad:', self.cast_squad)
        self.cast_fields = {}
        for key, label, suffix in [('character', 'Character', 'character'), ('weapon', 'Weapon', 'weapon'), ('vehicle', 'Vehicle', 'vehicle')]:
            field = PathField(f'{label} used to create this preview role. It must be available in the loaded map zone. This override does not edit the scenario palette.', suffix, lambda: self.project)
            field.changed.connect(lambda value, k=key: self.cast_change(k, value))
            field.searchRequested.connect(lambda f=field, s=suffix: self.window.search_tag(f, s))
            form.addRow(label + ':', field)
            self.cast_fields[key] = field
        split.addWidget(fields)
        split.setSizes([230, 440])
        layout.addWidget(split, 1)
        self.camera = QCheckBox('Spawn Cast at Game Camera')
        self.camera.setChecked(True)
        self.camera.setToolTip('Capture the game camera’s ground point. When unchecked, use each role’s debug spawn point if assigned, otherwise the performance’s XYZ position and facing.')
        layout.addWidget(self.camera)
        layout.addWidget(button('Refresh Cast', lambda: self.call('snapshot'), 'Refresh roles and palette defaults. Explicit cast overrides are retained for this performance.'))
        self.live_buttons = []
        def live(label, action, tip):
            b = button(label, lambda: self.control(action), tip)
            self.live_buttons.append(b)
            return b
        layout.addWidget(row(live('Create Preview Cast', 'PREVIEW', 'Replace Mantini’s current preview with up to 16 configured performance actors. Stop a running task set first.'),
                             live('Play Performance', 'PLAY', 'Cast the created preview and selected scenario squads into the active performance. Save and Load Saved Scenario after editing definitions.')))
        self.stop_preview = button('Stop Preview Performance', self.stop, 'Stop the performance belonging to this editor’s preview cast, retaining its actors. Remove Preview deletes them.')
        layout.addWidget(row(self.stop_preview,
                             live('Activate Existing Cast', 'ACTIVATE', 'Activate this named performance using scenario actors and its authored placement rules. No preview cast is created.')))
        layout.addWidget(live('Stop Selected Performance by Name', 'STOP_SELECTED', 'Stop the selected named performance, including instances using scenario actors. Other performances are unaffected.'))
        self.squad = QComboBox()
        self.squad.setToolTip('Scenario squad for the explicit Spawn / Erase actions below. Erase removes that scenario squad, including actors not created by Mantini.')
        layout.addWidget(self.squad)
        layout.addWidget(row(live('Spawn Selected Squad', 'SPAWN_SQUAD', 'Spawn the selected saved scenario squad.'),
                             live('Erase Selected Squad', 'ERASE_SQUAD', 'Erase the selected scenario squad, including its existing actors.')))
        return widget

    def field_changes(self):
        changes = []
        for field, read in self.fields:
            value = read()
            if value != field.get('display_value', field['value']):
                if field['kind'] == 'VECTOR':
                    value = [old if shown == new else new for old, shown, new in
                        zip(field['value'], field['display_value'], value)]
                changes.append((field, value))
        return changes

    def call(self, action, *args, callback=None, apply=True, **kwargs):
        if self.pending or self.finished:
            return
        changes = self.field_changes() if apply and self.state else ()
        self.pending = (self.worker.submit(self.editor.execute, action, args, kwargs, changes), callback)
        self.body.setEnabled(False)
        self.status.setText('Working…')

    def tick(self):
        if self.pending and self.pending[0].done():
            future, callback = self.pending
            self.pending = None
            try:
                result, snapshot, error = future.result()
                self.render(snapshot)
                if error:
                    self.status.setText(error)
                elif callback:
                    callback(result)
            except Exception as exc:
                self.status.setText(str(exc))
        reach = self.window.project is not None and self.window.project.game == 'reach'
        idle = not self.pending and not self.window._closing
        self.body.setEnabled(reach and idle)
        opened = self.state is not None
        self.pages.setEnabled(opened)
        self.performance.setEnabled(opened)
        for b in (self.save_button, self.copy_button, self.discard_button, self.load_button):
            b.setEnabled(opened)
        live = self.window.live.state
        connected = live.ready and not live.busy and not self.window.live_actions and not live.running
        self.recompile.setEnabled(opened and connected)
        self.load_button.setEnabled(opened and not live.busy and not self.window.live_actions)
        for b in self.live_buttons:
            b.setEnabled(opened and bool(self.state['names']) and connected)
        self.stop_preview.setEnabled(opened and live.connection == 'connected' and live.preview and not live.busy and not self.window.live_actions)
        if not reach:
            self.status.setText('Scenario performance editing currently requires a Reach project.')

    def render(self, state):
        self.state = state
        self.rendering = True
        try:
            clear(self.form)
            clear(self.blocks)
            self.fields = []
            self.rows.clear()
            self.performance.clear()
            if state is None:
                self.roles.clear()
                self.status.setText('Open a Reach scenario to edit its performances.')
                return
            self.scenario.setText(state['scenario'])
            self.performance.addItems(state['names'])
            self.performance.setCurrentIndex(state['active'])
            self.rows.addItems(state['rows'])
            self.rows.setCurrentRow(state['index'])
            self.breadcrumb.setText(' / '.join(map(str, state['path'])))
            self.back.setEnabled(len(state['path']) > 1)
            for field in state['fields']:
                self.add_field(field)
            for name, count in state['blocks']:
                path = [*state['path'], state['index'], name]
                self.blocks.addWidget(button(f'{name} ({count})', lambda _, p=path: self.call('navigate', p), 'Open the nested ' + name + ' definitions.'))
            self.save_button.setText('Save Scenario *' if state['dirty'] else 'Save Scenario')
            self.refresh_cast()
            self.status.setText('Unsaved scenario changes' if state['dirty'] else 'Scenario draft matches the saved file')
        finally:
            self.rendering = False
        self.render_cast_role(self.roles.currentRow())

    def add_field(self, field):
        kind, value = field['kind'], field['value']
        if kind == 'FLAG':
            widget = QCheckBox()
            widget.setChecked(value)
            read = widget.isChecked
        elif kind == 'CHOICE':
            widget = QComboBox()
            for key, label in field['choices']:
                widget.addItem(label, key)
            widget.setCurrentIndex(widget.findData(value))
            read = widget.currentData
        elif kind in {'INT', 'FLOAT'}:
            widget = QSpinBox() if kind == 'INT' else QDoubleSpinBox()
            widget.setRange(-2147483648, 2147483647)
            if kind == 'FLOAT':
                widget.setDecimals(6)
            widget.setValue(value)
            read = widget.value
        elif kind == 'VECTOR':
            components = []
            for number in value:
                spin = QDoubleSpinBox()
                spin.setRange(-1e9, 1e9)
                spin.setDecimals(6)
                spin.setValue(number)
                components.append(spin)
            widget = row(*components)
            read = lambda c=components: [spin.value() for spin in c]
        elif kind == 'REFERENCE':
            suffix = Path(value).suffix.lstrip('.') or {'sound effect': 'sound', 'animation graph': 'model_animation_graph'}.get(field['name'], '*')
            widget = PathField('Scenario tag reference. Browse or search within this project.', suffix, lambda: self.project)
            widget.setText(value)
            widget.searchRequested.connect(lambda w=widget, s=suffix: self.window.search_tag(w, s))
            read = widget.text
        elif field['name'].casefold() in {'fragment', 'script', 'script fragment', 'script text'} or '\n' in str(value):
            widget = QPlainTextEdit(str(value))
            widget.setMaximumHeight(90)
            read = widget.toPlainText
        else:
            widget = QLineEdit(str(value))
            read = widget.text
        widget.setToolTip(field['label'] + '. Edit the scenario draft; Apply Fields, navigation or Save commits this field in memory. Save Scenario writes the tag. Script fields execute only when the game runs the performance.')
        self.form.addRow(field['label'] + ':', widget)
        # Display precision must not alter untouched native float/vector values.
        self.fields.append((dict(field, display_value=read()), read))
        if kind == 'VECTOR' and len(value) == 3 and field['name'].casefold() == 'position':
            def pick_position():
                from .spatial_ui import pick_point
                try:
                    position = pick_point(self.window, project=self.project, scenario=self.state['scenario'], absolute=True)
                    if position is not None:
                        for spin, coordinate in zip(components, position):
                            spin.setValue(coordinate)
                except Exception as exc:
                    self.window.error(exc)
            self.form.addRow(button('Pick Position…', pick_position,
                'Pick absolute game XYZ for this scenario position. Updates the displayed draft field; Save Scenario and reload the map to use it in TagTest.'))
        palettes = {'Actor type': 'character', 'Weapon type': 'weapon', 'Vehicle type': 'vehicle'}
        if self.state['path'][-1] == 'Actors' and field['name'] in palettes:
            suffix = palettes[field['name']]
            picker = PathField('Choose a tag to reuse or append a scenario palette entry and assign it to this role. Use Assign Tag to apply.', suffix, lambda: self.project)
            picker.searchRequested.connect(lambda p=picker, s=suffix: self.window.search_tag(p, s))
            self.form.addRow(row(picker, button('Assign Tag', lambda _, p=picker, n=field['name']: self.call('set', n, 'REFERENCE', p.text(), palette=True), 'Add or reuse the tag in the scenario palette and assign this role.')))

    def select_row(self, index):
        if not self.rendering and self.state and index >= 0 and index != self.state['index']:
            self.call('navigate', self.state['path'], index)

    def go_back(self):
        path = self.state['path']
        if path[0] == 'scripting data' and len(path) == 3:
            self.call('navigate', ['thespian'], self.state['active'])
        elif len(path) > 1:
            self.call('navigate', path[:-2], path[-2])

    def refresh_cast(self):
        old_index = self.roles.currentRow()
        self.roles.clear()
        self.cast_rows = []
        for role in self.state['roles']:
            key = (self.state['active'], role['name'])
            current = self.casts.setdefault(key, dict(role, use_scenario=False, squad=''))
            for name in ('character', 'weapon', 'vehicle'):
                if current[name] == current.get('source_' + name, current[name]):
                    current[name] = role[name]
                current['source_' + name] = role[name]
            self.cast_rows.append(current)
            self.roles.addItem(role['name'])
        self.roles.setCurrentRow(max(0, min(old_index, len(self.cast_rows)-1)))
        previous = self.squad.currentText()
        self.squad.clear()
        self.squad.addItems(self.state['squads'])
        self.squad.setCurrentIndex(max(0, self.squad.findText(previous)))

    def render_cast_role(self, index):
        if self.rendering:
            return
        current = self.cast_rows[index] if 0 <= index < len(self.cast_rows) else None
        set_blocked(self.use_scenario, 'setChecked', bool(current and current['use_scenario']))
        self.use_scenario.setEnabled(current is not None)
        self.cast_squad.clear()
        self.cast_squad.addItem('')
        self.cast_squad.addItems(self.state['squads'] if self.state else ())
        self.cast_squad.setCurrentText(current['squad'] if current else '')
        self.cast_squad.setEnabled(bool(current and current['use_scenario']))
        for key, field in self.cast_fields.items():
            field.setText(current[key] if current else '')
            field.setEnabled(bool(current and not current['use_scenario']))

    def cast_change(self, key, value):
        index = self.roles.currentRow()
        if self.rendering or not 0 <= index < len(self.cast_rows):
            return
        self.cast_rows[index][key] = value
        if key == 'use_scenario':
            self.render_cast_role(index)

    def open_scenario(self, *_, discard=False):
        if not self.window.project or self.window.project.game != 'reach':
            self.status.setText('Select a Reach project first.')
            return
        if not self.may_discard(discard=discard):
            return
        scenario = self.state['scenario'] if discard and self.state else self.scenario.text() or self.window.item.scenario
        self.project = self.window.project
        def opened(_):
            self.casts.clear()
            self.render(self.state)
        self.call('open', self.project, scenario, callback=opened, apply=False)

    def save(self, *_):
        self.call('save', callback=lambda result: self.status.setText('Saved. Load Saved Scenario before playback. Backup: ' + result[1]))

    def save_copy(self):
        path, _ = QFileDialog.getSaveFileName(self, 'Save Scenario Copy', str(self.project.tags_root / self.state['scenario']), 'Scenario (*.scenario)')
        if path:
            if not Path(path).suffix:
                path += '.scenario'
            self.call('save', path, callback=lambda result: self.status.setText('Scenario copy saved: ' + result[1]))

    def control(self, action):
        casts = tuple(dict(row) for row in self.cast_rows)
        squad = self.squad.currentText() if action in {'SPAWN_SQUAD', 'ERASE_SQUAD'} else ''
        if action in {'SPAWN_SQUAD', 'ERASE_SQUAD'} and not squad:
            self.status.setText('Select a scenario squad.')
            return
        def ready(request):
            if action == 'LOAD':
                self.window.live_action('performance_load', self.project, request)
            else:
                self.window.live_action('performance', action, request)
        self.call('request', casts, self.camera.isChecked(), require_cast=action in {'PREVIEW', 'PLAY'}, squad=squad, callback=ready)

    def stop(self):
        if self.state:
            self.window.live_action('performance_stop', self.state['owner'])

    def may_discard(self, *, discard=False):
        if self.pending:
            self.window.error('Wait for the current performance operation to finish.')
            return False
        if not self.state or not (self.state['dirty'] or self.field_changes()):
            return True
        if discard:
            return QMessageBox.question(self, 'Discard performance changes?', 'Discard this scenario draft and reload the saved file?',
                QMessageBox.StandardButton.Discard | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel) == QMessageBox.StandardButton.Discard
        answer = QMessageBox.question(self, 'Unsaved performance changes', 'Save changes to ' + self.state['scenario'] + '?',
            QMessageBox.StandardButton.Save | QMessageBox.StandardButton.Discard | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Save)
        if answer == QMessageBox.StandardButton.Save:
            result, snapshot, error = self.worker.submit(self.editor.execute, 'save', (), {}, self.field_changes()).result()
            self.render(snapshot)
            if error:
                self.window.error(error)
                return False
        return answer != QMessageBox.StandardButton.Cancel

    def release(self):
        self.worker.submit(self.editor.close).result()
        self.casts.clear()
        self.render(None)
        self.project = None

    def finish(self):
        if self.finished:
            return
        self.timer.stop()
        self.worker.submit(self.editor.close).result()
        self.worker.shutdown(wait=False, cancel_futures=True)
        self.finished = True
