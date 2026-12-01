from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, fields, replace
from functools import partial
from pathlib import Path

from PySide6.QtCore import QByteArray, QObject, Qt, QTimer, Signal, Slot
from PySide6.QtGui import QAction, QActionGroup, QKeySequence, QUndoCommand, QUndoStack
from PySide6.QtWidgets import (QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox,
    QDoubleSpinBox, QFileDialog, QFormLayout, QGroupBox, QHBoxLayout, QInputDialog,
    QLabel, QLineEdit, QListWidget, QListWidgetItem, QMainWindow, QMessageBox,
    QPlainTextEdit, QScrollArea, QSlider, QSpinBox, QSplitter, QStackedWidget,
    QTabWidget, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget, QSizePolicy)

from mantini_core import mantini_tasks as tasks
from mantini_core import remote_mantini, mantini_spatial
from mantini_core.mantini_help import task_description

from . import __version__, document, exchange, exchange_ui
from .settings import GAMES, Project
from .themes import apply_theme
from .widgets import PathField, ProjectDialog, TagSearch, button, row
from .live import LiveSession
from .performance_ui import PerformancePanel
from .debug_ui import DebugState
from . import resources, game_support
from .resource_ui import EditableChoice, MarkerField, TaskChoice, ReferenceField
from .playlist_ui import PlaylistPanel
from .simple_ui import SimpleActions

PENDING = 'Launch TagTest and wait for the selected map to become ready.'


def blocked(widget, method, *args):
    old = widget.blockSignals(True)
    try:
        getattr(widget, method)(*args)
    finally:
        widget.blockSignals(old)


def group(title):
    box = QGroupBox(title)
    layout = QVBoxLayout(box)
    layout.setSpacing(5)
    return box, layout


def scroll(widget):
    area = QScrollArea()
    area.setWidgetResizable(True)
    area.setFrameShape(QScrollArea.Shape.NoFrame)
    area.setWidget(widget)
    return area


class Change(QUndoCommand):
    def __init__(self, window, after, label):
        super().__init__(label)
        self.window, self.before, self.after = window, window.item, after
        self.first_redo = True

    def undo(self):
        self.window.item = self.before
        self.window.render()
        self.window.render_arguments()

    def redo(self):
        self.window.item = self.after
        self.window.render()
        if not self.first_redo:
            self.window.render_arguments()
        self.first_redo = False


class Background(QObject):
    finished = Signal(int, object, object)

    def __init__(self, parent):
        super().__init__(parent)
        self.pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix='Mantini')
        self.counter = 0
        self.callbacks = {}
        self.finished.connect(self.deliver)

    def submit(self, work, callback):
        self.counter += 1
        token = self.counter
        self.callbacks[token] = callback
        future = self.pool.submit(work)
        def done(f):
            if f.cancelled():
                return
            try:
                result, error = f.result(), None
            except Exception as exc:
                result, error = None, exc
            self.finished.emit(token, result, error)
        future.add_done_callback(done)

    @Slot(int, object, object)
    def deliver(self, token, result, error):
        callback = self.callbacks.pop(token, None)
        if callback:
            callback(result, error)

    def close(self):
        self.callbacks.clear()
        self.pool.shutdown(wait=False, cancel_futures=True)


class DefinitionDialog(QDialog):
    """Preserve every existing squad/point field while editing typed values."""
    def __init__(self, parent, value):
        super().__init__(parent)
        self.value = value
        self.setWindowTitle('Edit ' + type(value).__name__)
        self.resize(550, 650)
        layout = QVBoxLayout(self)
        body = QWidget()
        form = QFormLayout(body)
        self.editors = {}
        for field in fields(value):
            current = getattr(value, field.name)
            if field.type is float:
                current = float(current)  # Dataclass defaults may be integer zero.
            suffix = {'character':'character', 'weapon':'weapon', 'secondary_weapon':'weapon', 'vehicle':'vehicle'}.get(field.name)
            if suffix:
                editor = PathField('Tag used by this squad.', suffix, lambda: parent.project)
                editor.setText(current)
                editor.searchRequested.connect(lambda e=editor, s=suffix: parent.search_tag(e, s))
            elif field.name == 'marker':
                editor = MarkerField(parent, self.reference, lambda: parent.item.scenario, current)
            elif field.name == 'object_name':
                editor = ReferenceField(parent, lambda: self.editors['space'].text(), lambda: parent.item.scenario, current)
            elif field.name in {'variant', 'vehicle_variant', 'team', 'space'}:
                choices = remote_mantini.TEAMS if field.name == 'team' else ('WORLD','OBJECT','PLAYER','ACTOR','VEHICLE') if field.name == 'space' else ()
                editor = EditableChoice(current, choices)
            else:
                editor = scalar_editor(current)
            editor.setToolTip(field.name.replace('_', ' ').capitalize() + '. Values are validated before being added to the task set.')
            self.editors[field.name] = editor
            form.addRow(field.name.replace('_', ' ').title(), editor)
        layout.addWidget(scroll(body))
        if 'character' in self.editors:
            self.variant_button = button('Refresh Variants', self.refresh_variants, 'Read variants from this squad’s selected character and vehicle models. Existing typed values are retained.')
            layout.addWidget(self.variant_button)
        layout.addWidget(button('Pick Position…', self.pick_position,
            'Pick exact XYZ from a calibrated screenshot or live game collision. Relative points use their configured live parent/marker. Applies to this draft only.'))
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def result_value(self):
        result = replace(self.value, **{name: scalar_value(editor) for name, editor in self.editors.items()})
        result.validate()
        return result

    def reference(self):
        from .spatial import reference_point
        value = replace(self.value, **{name: scalar_value(editor) for name, editor in self.editors.items()})
        return reference_point(value)

    def refresh_variants(self):
        window = self.parentWidget()
        if not window.project:
            window.error('Select a project first.'); return
        project = window.project
        sources = tuple(self.editors[key].text() for key in ('character', 'vehicle'))
        self.variant_button.setEnabled(False)
        def finished(result, error):
            from shiboken6 import isValid
            if not isValid(self) or not self.isVisible(): return
            self.variant_button.setEnabled(True)
            if project != window.project or sources != tuple(self.editors[k].text() for k in ('character', 'vehicle')): return
            if error: window.error(error); return
            for key, choices in result.items():
                editor = self.editors[key]; value = editor.text()
                editor.clear(); editor.addItems(('', *choices)); editor.setText(value)
        window.work.submit(lambda: resources.variants(project, *sources), finished)

    def pick_position(self):
        from .spatial import reference_point
        from .spatial_ui import pick_point
        window = self.parentWidget()
        try:
            value = replace(self.value, **{name: scalar_value(editor) for name, editor in self.editors.items()})
            if getattr(value, 'use_scenario', False):
                raise ValueError('Edit authored scenario points under Performance → Map Point Sets. Uncheck Use Scenario to make a manual task point.')
            if getattr(value, 'inherit_user', False):
                raise ValueError('This squad inherits the User Squad setup. Uncheck Inherit User before giving it a separate position.')
            point = pick_point(window, parent=self, reference=reference_point(value))
            if point is None:
                return
            for name, coordinate in zip(('x', 'y', 'z'), point):
                self.editors[name].setValue(coordinate)
            for name, enabled in (('from_camera', False), ('use_xyz', True), ('ready', True)):
                if name in self.editors:
                    self.editors[name].setChecked(enabled)
        except Exception as exc:
            window.error(exc)


def scalar_editor(value):
    if isinstance(value, bool):
        editor = QCheckBox()
        editor.setChecked(value)
    elif isinstance(value, int):
        editor = QSpinBox()
        editor.setRange(-100000, 100000)
        editor.setValue(value)
    elif isinstance(value, float):
        editor = QDoubleSpinBox()
        editor.setRange(-100000, 100000)
        editor.setDecimals(5)
        editor.setValue(value)
    else:
        editor = QLineEdit(str(value))
    return editor


def scalar_value(editor):
    if isinstance(editor, QCheckBox):
        return editor.isChecked()
    if isinstance(editor, (QSpinBox, QDoubleSpinBox)):
        return editor.value()
    return editor.text()


class MainWindow(QMainWindow):
    def __init__(self, settings, initial_project=None):
        super().__init__()
        self.settings = settings
        self.item = document.new_document()
        self.file_path = None
        self.library_rows = []
        self.library_errors = []
        self._library_generation = 0
        self.character_info = None
        self.projects = settings.projects()
        if initial_project and initial_project not in self.projects:
            self.projects.append(initial_project)
        self.project = initial_project or next((p for p in self.projects if p.root == settings.values.get('project')), None)
        if not initial_project and isinstance(settings.values.get('project_config'), dict):
            try:
                remembered = Project(**settings.values['project_config'])
                if remembered in self.projects:
                    self.project = remembered
            except TypeError:
                pass
        self.setup = dict(settings.values.get('setup', {}))
        self.undo = QUndoStack(self)
        self.undo.cleanChanged.connect(self.title)
        self.work = Background(self)
        self.active_task = 0
        self._rendering = False
        self._metadata_generation = 0
        self.lists = []
        self.loop_controls = []
        self.count_controls = []
        self.setup_fields = {}
        self.ai_ignore_player = bool(settings.values.get('ai_ignore_player', True))
        self.live = LiveSession(ai_ignore_player=self.ai_ignore_player)
        self.ignore_player_widgets = []
        self.live_actions = []
        self.live_widgets = []
        self.speed_widgets = []
        self.camera_widgets = []
        self.camera_choice = settings.values.get('camera_choice', '')
        self.debug_widgets = {}
        self._live_status = ''
        self._closing = self._close_ready = False
        self.debug = DebugState(self)
        self.theme = settings.values.get('theme', 'light')
        self.build_menu()
        body = QWidget()
        outer = QVBoxLayout(body)
        outer.setContentsMargins(8, 5, 8, 5)
        outer.setSpacing(6)
        self.project_combo = QComboBox()
        self.project_combo.setMinimumWidth(220)
        self.project_combo.setToolTip('Choose an editing kit. Foundry project configurations are imported read-only.')
        self.fill_projects()
        self.project_combo.activated.connect(self.select_project)
        self.tool_label = QLabel('Tool: Offline')
        self.tool_label.setToolTip(PENDING)
        self.map_label = QLabel('Map: —')
        self.map_label.setMaximumWidth(240)
        self.map_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.map_label.setToolTip('The scenario saved in this task set. No map is loaded into a game tool yet.')
        strip = QWidget()
        strip_layout = QHBoxLayout(strip)
        strip_layout.setContentsMargins(0, 0, 0, 0)
        strip_layout.addWidget(QLabel('Project:'))
        strip_layout.addWidget(self.project_combo, 1)
        self.project_button = button('Setup…', self.project_setup, 'Add an editing kit or edit its tags and data directories')
        strip_layout.addWidget(self.project_button)
        strip_layout.addWidget(self.live_button('Launch TagTest', self.launch_tool,
            'Launch a verified H2, H3, ODST or Reach TagTest and load the selected scenario. Starts with the mouse unlocked; Ctrl+M toggles capture. Use Help > Game Support to see which playback features your kit supports.', 'launch'))
        strip_layout.addWidget(self.live_button('Close TagTest', lambda: self.live_action('close_tool'),
            'Close only the TagTest process launched by this Mantini window.', 'close'))
        strip_layout.addSpacing(12)
        strip_layout.addWidget(self.tool_label)
        strip_layout.addStretch()
        strip_layout.addWidget(self.map_label)
        outer.addWidget(strip)
        self.views = QStackedWidget()
        outer.addWidget(self.views, 1)
        self.views.addWidget(self.build_simple())
        self.views.addWidget(self.build_advanced())
        self.setCentralWidget(body)
        self.status = QLabel('Ready — offline editor')
        self.status.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.statusBar().addWidget(self.status, 1)
        self.statusBar().addPermanentWidget(self.live_button('Stop Tasks', lambda: self.live_action('stop'),
            'Cancel the task sequence, movement and animation while keeping preview actors. Works while paused.', 'stop'))
        self.statusBar().addPermanentWidget(self.live_button('Remove Preview', lambda: self.live_action('stop', remove=True),
            'Stop playback and remove Mantini’s preview actors and vehicles. Scenario-owned actors are preserved.', 'remove'))
        self.statusBar().addPermanentWidget(QLabel(f'Mantini {__version__}'))
        self.resize(1460, 900)
        geometry = settings.values.get('geometry')
        if isinstance(geometry, str):
            self.restoreGeometry(QByteArray.fromBase64(geometry.encode()))
        self.set_theme(self.theme)
        self.set_mode(settings.values.get('mode', 'advanced'), resize=False)
        self.render()
        self.refresh_library()
        if settings.warning:
            self.status.setText(settings.warning)
        self.live_timer = QTimer(self)
        self.live_timer.setInterval(100)
        self.live_timer.timeout.connect(self.live_tick)
        self.live_timer.start()
        self.live_tick()
        self.debug.configure()

    def build_menu(self):
        file = self.menuBar().addMenu('&File')
        def action(menu, text, callback, shortcut=None):
            a = QAction(text, self)
            a.triggered.connect(callback)
            if shortcut:
                a.setShortcut(shortcut)
            menu.addAction(a)
            return a
        action(file, '&New task set', self.new, QKeySequence.StandardKey.New)
        action(file, '&Open preset…', self.open_file, QKeySequence.StandardKey.Open)
        action(file, '&Save', self.save_active, QKeySequence.StandardKey.Save).setToolTip('Save the playlist in Job, the scenario in Performance, or the task set in other views.')
        action(file, 'Save &As…', lambda: self.save_active(copy=True), QKeySequence.StandardKey.SaveAs).setToolTip('Save a copy of the document active in this tab.')
        action(file, 'Save Personal XML…', lambda: self.export_xml(personal=True)).setToolTip('Save the current task set and its referenced resources in your personal Bonobo library.')
        action(file, 'Export XML Bundle…', self.export_xml).setToolTip('Export the current task set, referenced point sets and squads to a folder. Keep the generated folders together.')
        action(file, 'Bonobo Libraries…', self.bonobo_libraries).setToolTip('Load, publish or unpublish saved task sets, squads and point sets.')
        action(file, 'Import Mantini Settings…', lambda: exchange_ui.import_settings(self)).setToolTip('Import Mantini2 XML or Bonobo settings as editor selections and map-origin profiles. No game commands run.')
        file.addSeparator()
        action(file, 'Project Setup…', self.project_setup)
        action(file, 'Map Setup…', self.map_setup)
        action(file, 'Launch TagTest', self.launch_tool)
        action(file, 'Reconnect TagTest', lambda: self.live_action('reconnect'))
        action(file, 'Refresh Library', self.refresh_library, 'F5')
        file.addSeparator()
        action(file, 'E&xit', self.close, QKeySequence.StandardKey.Quit)
        edit = self.menuBar().addMenu('&Edit')
        self.undo_action = self.undo.createUndoAction(self, 'Undo')
        self.undo_action.setShortcut(QKeySequence.StandardKey.Undo)
        edit.addAction(self.undo_action)
        self.redo_action = self.undo.createRedoAction(self, 'Redo')
        self.redo_action.setShortcut(QKeySequence.StandardKey.Redo)
        edit.addAction(self.redo_action)
        self.undo.canUndoChanged.connect(self.update_undo_actions)
        self.undo.canRedoChanged.connect(self.update_undo_actions)
        view = self.menuBar().addMenu('&View')
        self.mode_actions = {}
        modes = QActionGroup(self)
        for key, label in [('simple', 'Simple Mode'), ('advanced', 'Advanced Mode')]:
            a = action(view, label, partial(self.set_mode, key))
            a.setCheckable(True)
            modes.addAction(a)
            self.mode_actions[key] = a
        view.addSeparator()
        self.theme_actions = {}
        themes = QActionGroup(self)
        for key in ('light', 'dark'):
            a = action(view, key.title() + ' Mode', partial(self.set_theme, key))
            a.setCheckable(True)
            themes.addAction(a)
            self.theme_actions[key] = a
        help_menu = self.menuBar().addMenu('&Help')
        action(help_menu, 'Game Support…', lambda: self.message('Game Support', game_support.description(self.project.game if self.project else '')))
        action(help_menu, 'Preset Details…', self.details)
        action(help_menu, 'Library Issues…', lambda: self.message('Library issues', '\n'.join(self.library_errors) or 'No library import errors.'))
        action(help_menu, 'About Mantini', lambda: self.message('Mantini',
            f'Mantini {__version__}\nStandalone animation and task editor for Foundry.\n\nReach preview/task playback, performance editing/casting and Bonobo library exchange are available. H2, H3 and ODST support live map controls. See Help → Game Support for the selected project.\n\nSource: mantini/src\nLicense: GNU GPL version 3; bundled dependency notices are included beside the executable.'))

    def build_setup(self, advanced):
        box, layout = group('User Squad' if advanced else 'Character')
        form = QFormLayout()
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        squad = QComboBox()
        squad.setEditable(True)
        squad.setToolTip('H3/ODST: an empty authored squad in the selected scenario. Its character, weapons, variant, team and spawn positions are used. Mantini refuses to take over existing actors. Other task targets bind to scenario squads with the same names.')
        squad.lineEdit().editingFinished.connect(lambda w=squad: self.setup_change('scenario_squad', w.currentText()))
        self.setup_fields.setdefault('scenario_squad', []).append(squad)
        squad_row = row(squad, button('Select', self.choose_scenario_squad,
            'Read named squads from the scenario selected in Map Setup; selecting one also reads its character animations. Used by H3 and ODST.'))
        form.addRow('Scenario Squad:', squad_row)
        if not hasattr(self, 'setup_rows'): self.setup_rows = []
        self.setup_rows.append(('scenario_squad', form.labelForField(squad_row), squad_row))
        for key, label, suffix in [('character', 'Character', 'character'), ('variant', 'Variant', ''),
                                   ('weapon', 'Weapon', 'weapon'), ('vehicle', 'Vehicle', 'vehicle')]:
            if suffix:
                widget = PathField(f'{label} tag from the selected project. Browse or search to select it.', suffix, lambda: self.project)
                widget.changed.connect(partial(self.setup_change, key))
                widget.searchRequested.connect(partial(self.search_tag, widget, suffix))
            else:
                widget = QComboBox()
                widget.setEditable(True)
                widget.setToolTip('Model variant for the selected character. Refresh reads variants from its tags.')
                widget.lineEdit().editingFinished.connect(lambda w=widget: self.setup_change('variant', w.currentText()))
                widget.activated.connect(lambda _, w=widget: self.setup_change('variant', w.currentText()))
            self.setup_fields.setdefault(key, []).append(widget)
            form.addRow(label + ':', widget)
            self.setup_rows.append((key, form.labelForField(widget), widget))
        if advanced:
            count = QSpinBox()
            count.setRange(1, 8)
            count.setToolTip('Number of actors in the main User Squad; saved with this task set.')
            count.editingFinished.connect(lambda: self.change('User Squad count', main_count=count.value()))
            self.count_controls.append(count)
            form.addRow('Count:', count)
            team = QComboBox()
            team.addItems(remote_mantini.TEAMS)
            team.activated.connect(lambda _: self.setup_change('team', team.currentText()))
            team.setToolTip('Team for the User Squad when live playback is connected.')
            self.setup_fields.setdefault('team', []).append(team)
            form.addRow('Team:', team)
            self.setup_rows.append(('team', form.labelForField(team), team))
        layout.addLayout(form)
        weapon = QCheckBox('Weapon Up')
        weapon.setToolTip('Keep the preview actor’s weapon raised when the live preview is created.')
        weapon.setChecked(self.setup.get('weapon_up', True))
        weapon.clicked.connect(partial(self.setup_change, 'weapon_up'))
        self.setup_fields.setdefault('weapon_up', []).append(weapon)
        layout.addWidget(row(weapon, button('Refresh', self.read_character, 'Read animation names and variants from the selected character tags')))
        if advanced:
            layout.addWidget(self.live_button('Create / Respawn', self.create_preview,
                'Read the current character tags and create or respawn the User Squad at its configured origin. The actor’s tags must be available in the loaded map zone.', 'create'))
        return box

    def build_options(self):
        box, layout = group('Job Options')
        loop, reset = QCheckBox('Loop'), QCheckBox('Reset Position')
        loop.setToolTip('Repeat the task sequence from its Loop Start boundary.')
        reset.setToolTip('Reset the User Squad to its start before each playback pass.')
        loop.clicked.connect(lambda value: self.change('Loop', loop=value))
        reset.clicked.connect(lambda value: self.change('Reset position', reset_position=value))
        self.loop_controls.append((loop, reset))
        layout.addWidget(row(loop, reset))
        return box

    def build_debug(self):
        box, layout = group('Game / Debug')
        layout.addWidget(QLabel('Game Speed:'))
        slider = QSlider(Qt.Orientation.Horizontal)
        slider.setRange(0, 1000)
        slider.setValue(100)
        speed = QDoubleSpinBox()
        speed.setRange(0, 10)
        speed.setSingleStep(.1)
        speed.setValue(1)
        layout.addWidget(row(slider, speed))
        slider.setToolTip('Simulation speed: zero pauses game ticks and task waits. Release to apply.')
        speed.setToolTip('Simulation speed. Press Enter or leave the field to apply.')
        slider.valueChanged.connect(lambda value: blocked(speed, 'setValue', value / 100))
        slider.sliderReleased.connect(lambda: self.live_action('control', 'SPEED', speed=slider.value()/100))
        speed.editingFinished.connect(lambda: self.live_action('control', 'SPEED', speed=speed.value()))
        self.speed_widgets.append((slider, speed))
        self.live_widgets.extend([(slider, 'speed', slider.toolTip()), (speed, 'speed', speed.toolTip())])
        layout.addWidget(row(self.live_button('Pause', lambda: self.live_action('control', 'SPEED', speed=0), 'Pause simulation, including task waits.', 'speed'),
                             self.live_button('Resume', lambda: self.live_action('control', 'SPEED', speed=1), 'Resume simulation at normal speed, including after a paused reconnect.', 'speed')))
        layout.addWidget(QLabel('Camera:'))
        camera = QComboBox()
        camera.addItem('Choose camera…', '')
        for label, value in [('Free Camera', 'FREE_CAMERA'), ('Follow Character', 'FOLLOW'), ('Player Camera', 'PLAYER_CAMERA')]:
            camera.addItem(label, value)
        camera.addItem('Other Camera (readback)', 'OTHER_CAMERA')
        camera.model().item(camera.count()-1).setEnabled(False)
        camera.setCurrentIndex(max(0, camera.findData(self.camera_choice)))
        camera.setToolTip('Apply a camera mode. Follow requires a living preview; Player restores the player camera.')
        camera.activated.connect(lambda _: self.choose_camera(camera.currentData()))
        self.camera_widgets.append(camera)
        self.live_widgets.append((camera, 'camera', camera.toolTip()))
        layout.addWidget(camera)
        ignore_player = QCheckBox('AI Ignore Player')
        ignore_player.setChecked(self.ai_ignore_player)
        ignore_player.setToolTip('Make all AI disregard players, including the player camera character. Applies immediately when a map is ready and after each Mantini map load/reset. Uncheck to restore normal player awareness. Remembered between sessions; enabled by default. Does not change AI relationships with other squads.')
        ignore_player.clicked.connect(self.ignore_player_change)
        self.ignore_player_widgets.append(ignore_player)
        layout.addWidget(ignore_player)
        layout.addWidget(self.debug.readback_controls())
        for key, label in [(k, v[0]) for k, v in remote_mantini.DEBUG_FLAGS.items()] + [('motion_blur', 'Motion Blur'), ('character_only', 'Preview Character Only')]:
            check = QCheckBox(label)
            check.setChecked(key == 'motion_blur')
            check.setToolTip('Live readback displays the current game setting. Edits are retained until Apply Debug or Refresh From Tool. Preview Character Only filters to the first User Squad actor and requires a living preview.' if key == 'character_only' else 'Live readback displays the current game setting. Changing this checkbox makes a local edit; Apply Debug sends it. Auto Refresh preserves unapplied edits.')
            check.clicked.connect(lambda value, k=key: self.debug_change(k, value))
            self.debug_widgets.setdefault(key, []).append(check)
            layout.addWidget(check)
        layout.addWidget(self.live_button('Apply Debug', self.apply_debug, 'Apply the complete checkbox selection and preview filter to TagTest, then read back the actual settings.', 'control'))
        layout.addWidget(self.debug.animation_controls())
        layout.addWidget(self.live_button('Check Actor', lambda: self.live_action('control', 'STATUS'), 'Read the User Squad’s live actor, movement and animation status.', 'remove'))
        layout.addStretch()
        return box

    def preset_list(self):
        widget = QWidget()
        layout = QVBoxLayout(widget)
        layout.setContentsMargins(0, 0, 0, 0)
        search = QLineEdit()
        search.setPlaceholderText('Search task sets…')
        search.setToolTip('Filter the project’s Mantini2, Bonobo and Foundry presets by name or category.')
        listing = QListWidget()
        listing.setAlternatingRowColors(True)
        listing.setToolTip('Double-click a preset to load it. Existing unsaved edits are checked before replacing the current job.')
        listing.itemDoubleClicked.connect(self.open_library_item)
        search.textChanged.connect(lambda text: self.filter_library(listing, text))
        layout.addWidget(search)
        layout.addWidget(listing, 1)
        self.lists.append((listing, search))
        return widget, listing

    def build_simple(self):
        body = QSplitter()
        left = QWidget()
        layout = QVBoxLayout(left)
        layout.setContentsMargins(0, 0, 5, 0)
        layout.addWidget(self.build_setup(False))
        self.simple = SimpleActions(self)
        layout.addWidget(self.simple, 1)
        layout.addWidget(button('Advanced Mode', lambda: self.set_mode('advanced'), 'Open Bonobo-style task editing without losing the current setup'))
        body.addWidget(left)
        body.addWidget(scroll(self.build_debug()))
        body.setSizes([500, 330])
        return body

    def build_advanced(self):
        splitter = QSplitter()
        left = QWidget()
        layout = QVBoxLayout(left)
        layout.setContentsMargins(0, 0, 3, 0)
        layout.addWidget(self.build_setup(True))
        layout.addWidget(self.build_options())
        origin, origin_layout = group('Mantini Origin')
        origin_layout.addWidget(button('Map Setup…', self.map_setup, 'Choose the scenario recorded in this task set'))
        origin_layout.addWidget(row(button('Edit Origin…', lambda: self.edit_spawn_point('origin'), 'Choose camera capture, a scenario point, or exact XYZ coordinates for spawning.'),
                                    button('Destination…', lambda: self.edit_spawn_point('destination'), 'Configure the point used by Teleport to Destination tasks.')))
        origin_layout.addWidget(row(self.live_button('Load Map', self.load_map, 'Load the scenario selected in Map Setup.', 'map'),
                                   self.live_button('Reset Map', lambda: self.load_map(True), 'Stop the preview and reset the loaded map.', 'map')))
        layout.addWidget(origin)
        layout.addStretch()
        layout.addWidget(button('Simple Mode', lambda: self.set_mode('simple'), 'Return to the compact Mantini2 layout'))
        splitter.addWidget(scroll(left))
        self.tabs = QTabWidget()
        self.tabs.addTab(self.build_animations(), 'Play Animations')
        self.tabs.addTab(self.build_job(), 'Job')
        self.tabs.addTab(self.build_creator(), 'Job Creator')
        self.tabs.addTab(self.build_definitions('squads'), 'Squads')
        self.tabs.addTab(self.build_definitions('points'), 'Point Sets')
        self.performances = PerformancePanel(self)
        self.tabs.addTab(self.performances, 'Performance')
        self.tabs.setTabToolTip(5, 'Edit Reach scenario performances, roles, lines, actions and map points; create or bind a cast for playback.')
        self.tabs.currentChanged.connect(self.update_undo_actions)
        self.tabs.setCurrentIndex(min(5, max(0, self.settings.values.get('active_tab', 2))))
        splitter.addWidget(self.tabs)
        splitter.addWidget(scroll(self.build_debug()))
        splitter.setSizes([290, 900, 265])
        splitter.setChildrenCollapsible(False)
        return splitter

    def build_job(self):
        widget = QSplitter()
        left = QWidget()
        layout = QVBoxLayout(left)
        library, listing = self.preset_list()
        layout.addWidget(library)
        layout.addWidget(row(button('Load Selected', lambda: self.open_library_item(listing.currentItem()), 'Load the selected task set'),
                             self.live_button('Run Job', self.run_tasks, 'Run the loaded job; load a highlighted library entry first.', 'create')))
        widget.addWidget(left)
        self.playlist = PlaylistPanel(self, listing)
        widget.addWidget(self.playlist)
        widget.setSizes([440, 430])
        return widget

    def build_animations(self):
        widget = QWidget()
        layout = QVBoxLayout(widget)
        search = QLineEdit()
        search.setPlaceholderText('Filter animations…')
        layout.addWidget(search)
        self.animations = QListWidget()
        self.animations.setToolTip('Refresh the User Squad character to read its animation graph. Double-click an animation to add it to the job.')
        self.animations.itemDoubleClicked.connect(self.add_animation)
        search.textChanged.connect(lambda text: self.filter_library(self.animations, text))
        layout.addWidget(self.animations)
        layout.addWidget(row(button('Add to Job', self.add_animation, 'Append the selected animation to the task list'),
                             self.live_button('Play', self.play_animation, 'Create the preview and play the selected animation using the current Loop and Reset Position options.', 'create')))
        return widget

    def build_creator(self):
        widget = QSplitter(Qt.Orientation.Vertical)
        top = QWidget()
        layout = QHBoxLayout(top)
        library, listing = self.preset_list()
        layout.addWidget(library, 1)
        controls = QWidget()
        manage = QVBoxLayout(controls)
        manage.setContentsMargins(2, 0, 0, 0)
        manage.addWidget(QLabel('Task Set:'))
        self.name = QLineEdit()
        self.name.setToolTip('Task set name written into JSON and legacy exports.')
        self.name.editingFinished.connect(lambda: self.change('Rename task set', name=self.name.text()))
        manage.addWidget(self.name)
        self.category = QLineEdit()
        self.category.setPlaceholderText('Category')
        self.category.setToolTip('Category used by task-set filtering.')
        self.category.editingFinished.connect(lambda: self.change('Task set category', category=self.category.text()))
        manage.addWidget(self.category)
        run = self.live_button('Run Job', self.run_tasks, 'Validate and run the current edited task list. Saving first is not required.', 'create')
        run.setProperty('run', True)
        manage.addWidget(run)
        manage.addWidget(row(button('New', self.new, 'Start an empty task set'), button('Duplicate', self.duplicate_job, 'Create an unsaved copy of the current task set')))
        manage.addWidget(row(button('Save', self.save, 'Save this job as a Foundry JSON preset'), button('Save As…', lambda: self.save(True), 'Save a copy without replacing the source preset')))
        manage.addWidget(row(button('Personal XML…', lambda: self.export_xml(personal=True), 'Save the current edited job and its dependencies in your personal Bonobo XML library. Then select it to Publish.'),
                             button('Export XML…', self.export_xml, 'Export the current job and its dependencies to a folder. Unsupported XML conversions are reported before writing any files.')))
        publish = button('Publish', lambda: self.publish_selected(listing, 'SHARED'), 'Move the highlighted saved personal XML file into the shared library, copying its dependencies. Save Personal XML first to include editor changes.', enabled=False)
        unpublish = button('Unpublish', lambda: self.publish_selected(listing, 'PERSONAL'), 'Move the highlighted saved shared XML file into your personal library. Shared dependencies remain available to other jobs.', enabled=False)
        def selection_changed():
            selected = listing.currentItem()
            path = Path(selected.data(Qt.ItemDataRole.UserRole)) if selected else None
            scope = selected.data(Qt.ItemDataRole.UserRole + 1) if selected else ''
            native = path is not None and path.suffix.lower() == '.xml' and path.parent.name == 'task_sets'
            publish.setEnabled(native and scope == 'Personal')
            unpublish.setEnabled(native and scope == 'Shared')
        listing.itemSelectionChanged.connect(selection_changed)
        manage.addWidget(row(publish, unpublish))
        manage.addWidget(button('Bonobo Libraries…', self.bonobo_libraries, 'Browse personal, shared and subscribed group task sets, squads and point sets.'))
        manage.addWidget(button('Load Selected', lambda: self.open_library_item(listing.currentItem()), 'Load the selected preset from the library'))
        manage.addStretch()
        layout.addWidget(controls)
        widget.addWidget(top)
        bottom = QSplitter()
        palette, palette_layout = group('Task Types')
        filter = QLineEdit()
        filter.setPlaceholderText('Filter task types…')
        palette_layout.addWidget(filter)
        self.task_types = QListWidget()
        for kind, label in tasks.TASK_LABELS.items():
            if kind == 'UNSUPPORTED':
                continue
            item = QListWidgetItem(label)
            item.setData(Qt.ItemDataRole.UserRole, kind)
            item.setToolTip(task_description(kind, label))
            self.task_types.addItem(item)
        filter.textChanged.connect(lambda text: self.filter_library(self.task_types, text))
        self.task_types.itemDoubleClicked.connect(self.add_task)
        palette_layout.addWidget(self.task_types)
        palette_layout.addWidget(button('Add Task', self.add_task, 'Append the selected task type to this job'))
        bottom.addWidget(palette)
        sequence, sequence_layout = group('Tasks')
        self.sequence = QListWidget()
        self.sequence.setAlternatingRowColors(True)
        self.sequence.currentRowChanged.connect(self.select_task)
        sequence_layout.addWidget(self.sequence)
        sequence_layout.addWidget(row(button('Duplicate', self.duplicate_task, 'Duplicate the selected task after itself'), button('Remove', self.remove_task, 'Remove the selected task')))
        sequence_layout.addWidget(row(button('Up', lambda: self.move_task(-1), 'Move the selected task earlier'), button('Down', lambda: self.move_task(1), 'Move the selected task later')))
        sequence_layout.addWidget(button('Set Loop Start', self.set_loop_start, 'Repeat from the selected task on subsequent loop passes'))
        bottom.addWidget(sequence)
        args, args_layout = group('Arguments')
        self.all_arguments = QCheckBox('All task fields')
        self.all_arguments.setToolTip('Expose all preserved task fields, including start/end scripts and advanced movement options.')
        self.all_arguments.clicked.connect(self.render_arguments)
        args_layout.addWidget(self.all_arguments)
        self.arguments = QWidget()
        self.argument_form = QFormLayout(self.arguments)
        self.argument_form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        args_layout.addWidget(scroll(self.arguments))
        bottom.addWidget(args)
        bottom.setSizes([205, 320, 285])
        widget.addWidget(bottom)
        widget.setSizes([275, 500])
        return widget

    def build_definitions(self, kind):
        widget = QWidget()
        layout = QVBoxLayout(widget)
        tree = QTreeWidget()
        tree.setHeaderLabels(['Name', 'Character' if kind == 'squads' else 'Position', 'Details'])
        tree.setToolTip('Definitions stored in the current task set. Double-click to edit; legacy source metadata is retained.')
        tree.itemDoubleClicked.connect(lambda *_: self.edit_definition(kind))
        setattr(self, kind + '_tree', tree)
        layout.addWidget(tree)
        layout.addWidget(row(button('Add', lambda: self.edit_definition(kind, new=True), 'Add a definition to this task set'),
                             button('Edit', lambda: self.edit_definition(kind), 'Edit the selected definition'),
                             button('Remove', lambda: self.remove_definition(kind), 'Remove the selected definition; referencing tasks are retained'),
                             button('Import…', lambda: self.import_definitions(kind), 'Import Mantini or Bonobo XML / Foundry JSON definitions')))
        library_kind = 'SQUADS' if kind == 'squads' else 'POINTS'
        layout.addWidget(row(button('Personal XML…', lambda: self.export_xml(kind=library_kind, personal=True), 'Save the selected squad or whole point set and its parent squads in your personal library.'),
                             button('Export XML…', lambda: self.export_xml(kind=library_kind), 'Export the selected squad or whole point set and its parent squads to a folder.'),
                             button('Bonobo Libraries…', lambda: self.bonobo_libraries(kind=library_kind), 'Load, publish or unpublish saved definitions.')))
        if kind == 'squads':
            layout.addWidget(self.live_button('Test Squad', self.test_squad,
                'Spawn the selected squad, the User Squad and their required parent squads without executing the task list.', 'create'))
        return widget

    def live_button(self, text, callback, tooltip, requirement):
        widget = button(text, callback, tooltip)
        self.live_widgets.append((widget, requirement, tooltip))
        return widget

    def live_action(self, action, *args, callback=None, **kwargs):
        self.flush_editor()
        try:
            future = self.live.submit(action, *args, **kwargs)
            self.live_actions.append((future, callback, action))
        except Exception as exc:
            self.error(exc)

    def launch_tool(self):
        if not self.project or self.project.game not in game_support.LIVE_GAMES:
            self.error('Select an H2, H3, ODST or Reach project for live map controls.')
            return
        self.flush_editor()
        if not self.item.scenario:
            self.map_setup()
        if self.item.scenario:
            self.live_action('launch', self.project, self.item.scenario)

    def load_map(self, reset=False):
        self.flush_editor()
        if not self.item.scenario:
            self.map_setup()
        if self.item.scenario:
            self.live_action('load_map', self.item.scenario, reset=reset)

    def create_preview(self):
        self.flush_editor()
        self.live_action('preview', dict(self.setup), self.item, callback=self.accept_character)

    def run_tasks(self):
        self.flush_editor()
        self.live_action('run', dict(self.setup), self.item, callback=self.accept_character)

    def play_animation(self):
        item = self.animations.currentItem()
        if not item:
            self.error('Refresh the character tags, then select an animation.')
            return
        self.flush_editor()
        job = tasks.TaskSet('Play Animation', 'Animation', (tasks.Task('ANIMATION', animation=item.text()),),
            loop=self.item.loop, reset_position=self.item.reset_position, main_count=self.item.main_count,
            scenario=self.item.scenario)
        self.live_action('run', dict(self.setup), job, callback=self.accept_character)

    def test_squad(self):
        selected = self.squads_tree.currentItem()
        if selected:
            self.live_action('preview', dict(self.setup), self.item, squad=selected.text(0), callback=self.accept_character)
        else:
            self.error('Select a squad to test.')

    def accept_character(self, info):
        if info is None:
            return
        self.character_info = info
        self.debug.metadata(info)
        selected = self.animations.currentItem()
        name = selected.text() if selected else ''
        self.setup['character'] = info.character
        self.animations.clear()
        self.animations.addItems(info.animations)
        matches = self.animations.findItems(name, Qt.MatchFlag.MatchExactly)
        if matches:
            self.animations.setCurrentItem(matches[0])
        for combo in self.setup_fields['variant']:
            combo.blockSignals(True)
            combo.clear()
            combo.addItem('')
            combo.addItems(info.variants)
            combo.setCurrentText(self.setup.get('variant', ''))
            combo.blockSignals(False)
        self.render_setup()
        self.simple.metadata(info)

    def choose_scenario_squad(self):
        from .scenario_playback import catalog, GAMES
        if not self.project or self.project.game not in GAMES:
            self.error('Scenario Squad selection is for H3/ODST. Reach creates its preview from the character fields.')
            return
        project, scenario = self.project, self.item.scenario
        if not scenario:
            self.error('Choose a scenario in Map Setup first.')
            return
        def finish(definitions):
            if project != self.project or scenario != self.item.scenario:
                return
            if not definitions:
                self.error('This scenario has no named squads. Add prepared AI in the scenario editor first.')
                return
            names = sorted(definitions)
            selected, ok = QInputDialog.getItem(self, 'Scenario Squad', 'Squad:', names, 0, False)
            if not ok: return
            self.setup_change('scenario_squad', selected)
            characters = definitions[selected]
            if len(characters) == 1:
                self.setup_change('character', characters[0])
                self.read_character()
        self.work.submit(lambda: catalog(project, scenario), finish)

    def debug_change(self, key, value):
        self.debug.edit(key if key == 'motion_blur' else 'debug_' + key, value)

    def choose_camera(self, value):
        if value not in {'FREE_CAMERA', 'FOLLOW', 'PLAYER_CAMERA'}:
            return
        self.camera_choice = value
        self.debug.camera(value)

    def ignore_player_change(self, enabled):
        self.ai_ignore_player = bool(enabled)
        for check in self.ignore_player_widgets:
            blocked(check, 'setChecked', enabled)
        self.live_action('set_ignore_player', enabled)

    def apply_debug(self):
        self.debug.apply_debug()

    def edit_spawn_point(self, key, *, scenario=None, origin_offset=None):
        default = {'from_camera': True} if key == 'origin' else {'x': 3.0}
        value = remote_mantini.Point(**self.setup.get(key, default))
        dialog = QDialog(self)
        dialog.setWindowTitle('Mantini ' + key.title())
        dialog.resize(500, 340)
        layout = QFormLayout(dialog)
        mode = QComboBox()
        mode.addItems(['From Game Camera', 'World XY (ground height)', 'World XYZ', 'Scenario Point', 'Object Relative XYZ'])
        mode.setCurrentIndex(4 if value.space != 'WORLD' else 0 if value.from_camera else 3 if value.scenario_reference else 2 if value.use_xyz else 1)
        mode.setToolTip('Camera captures a solid surface under TagTest’s crosshair. XY uses Mantini’s ground placement; XYZ uses exact game coordinates.')
        layout.addRow('Source:', mode)
        reference = QComboBox()
        reference.setEditable(True)
        reference.addItems([p.name for p in self.item.points if p.use_scenario])
        reference.setCurrentText(value.scenario_reference)
        reference.setToolTip('A point already authored in the loaded scenario, as point_set/point_name.')
        layout.addRow('Scenario Point:', reference)
        space = QComboBox()
        for label, name in (('Scenario Object', 'OBJECT'), ('Player', 'PLAYER'), ('Preview Actor', 'ACTOR'), ('Preview Vehicle', 'VEHICLE')):
            space.addItem(label, name)
        space.setCurrentIndex(max(0, space.findData(value.space)))
        space.setToolTip('Reference frame for relative coordinates. Preview Actor/Vehicle uses the named Mantini squad; Player uses player 0.')
        object_name = ReferenceField(self, lambda: space.currentData(), lambda: self.item.scenario if scenario is None else scenario, value.object_name)
        def marker_reference():
            if mode.currentIndex() != 4: return None
            return remote_mantini.Point(space=space.currentData(), object_name=object_name.text().strip(),
                marker=marker.text().strip(), actor_index=actor.value(), follow=follow.isChecked())
        marker = MarkerField(self, marker_reference, lambda: self.item.scenario if scenario is None else scenario, value.marker)
        object_name.setPlaceholderText('User Squad or scenario object')
        object_name.setToolTip('Scenario object name or preview squad name. Use User Squad for the main actors.')
        marker.setToolTip('Optional model marker used as the relative frame. Leave empty to use the object root.')
        actor = QSpinBox()
        actor.setRange(1, 8)
        actor.setValue(value.actor_index)
        actor.setToolTip('One-based actor index within the referenced preview squad.')
        follow = QCheckBox('Follow Reference')
        follow.setChecked(value.follow)
        follow.setToolTip('Continue following this reference after placement, including its marker animation.')
        for label, widget in (('Relative To:', space), ('Object / Squad:', object_name), ('Marker:', marker), ('Actor:', actor), ('', follow)):
            layout.addRow(label, widget)
        editors = {}
        for field in ('x', 'y', 'z', 'yaw', 'pitch', 'roll'):
            editor = QDoubleSpinBox()
            editor.setRange(-100000, 100000)
            editor.setDecimals(4)
            editor.setValue(getattr(value, field))
            editor.setToolTip('Game units. The map’s origin XY offset is added to manual X/Y coordinates.' if field in {'x', 'y', 'z'} else 'Angle in radians.')
            layout.addRow(field.title() + ':', editor)
            editors[field] = editor
        def sync():
            index = mode.currentIndex()
            layout.setRowVisible(reference, index == 3)
            for key, editor in editors.items():
                editor.setEnabled(index in (1, 2, 4) and (key != 'z' or index in (2, 4)) or index == 0 and key in {'yaw', 'pitch'})
            for widget in (space, object_name, marker, actor, follow):
                layout.setRowVisible(widget, index == 4)
            object_name.setEnabled(space.currentData() != 'PLAYER')
            actor.setEnabled(space.currentData() in {'ACTOR', 'VEHICLE'})
        mode.currentIndexChanged.connect(sync)
        space.currentIndexChanged.connect(sync)
        sync()
        def pick():
            from .spatial import reference_point
            from .spatial_ui import pick_point
            try:
                frame = remote_mantini.Point(space=space.currentData(), object_name=object_name.text().strip(),
                    marker=marker.text().strip(), actor_index=actor.value(), follow=follow.isChecked()) if mode.currentIndex() == 4 else None
                point = pick_point(self, parent=dialog, scenario=scenario, origin_offset=origin_offset,
                    reference=reference_point(frame) if frame else None)
                if point is not None:
                    mode.setCurrentIndex(4 if frame else 2)
                    for name, coordinate in zip(('x', 'y', 'z'), point):
                        editors[name].setValue(coordinate)
            except Exception as exc:
                self.error(exc)
        layout.addRow(button('Pick Position…', pick, 'Choose a point in a screenshot using four-anchor calibration, a camera height plane or live TagTest collision. The map origin is accounted for automatically.'))
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addRow(buttons)
        while dialog.exec():
            try:
                index = mode.currentIndex()
                point = remote_mantini.Point(**{f: w.value() if w.isEnabled() else 0.0 for f, w in editors.items()},
                    from_camera=index == 0, use_xyz=index in (2, 4),
                    scenario_reference=reference.currentText().strip() if index == 3 else '',
                    space=space.currentData() if index == 4 else 'WORLD',
                    object_name=object_name.text().strip() if index == 4 else '', marker=marker.text().strip() if index == 4 else '',
                    actor_index=actor.value() if index == 4 else 1, follow=follow.isChecked() if index == 4 else False)
                point.validate()
                if index == 3 and not point.scenario_reference:
                    raise ValueError('Enter a scenario point as point_set/point_name.')
                self.setup[key] = asdict(point)
                break
            except ValueError as exc:
                self.error(exc)

    def live_tick(self):
        pending, self.live_actions = self.live_actions, []
        for future, callback, action in pending:
            if not future.done():
                self.live_actions.append((future, callback, action))
                continue
            try:
                value = future.result()
                if callback:
                    callback(value)
            except Exception as exc:
                if not self._closing:
                    self.error(exc)
            if action == 'shutdown':
                self._close_ready = True
                self.close()
                return
        state = self.live.poll()
        active = bool(state.pid and state.connection not in {'closed', 'exited', 'error', 'offline'})
        idle = not state.busy and not self.live_actions and not self._closing
        reach = self.project is not None and self.project.game == 'reach'
        launchable = self.project is not None and self.project.game in game_support.LIVE_GAMES
        for camera in self.camera_widgets:
            camera.model().item(camera.findData('FOLLOW')).setEnabled(reach and state.playback)
        self.tool_label.setText(f'TagTest {state.pid}: {state.connection}' if state.pid else 'Tool: Offline')
        self.tool_label.setToolTip(state.error or state.status)
        self.project_combo.setEnabled(not active and idle and not self.performances.pending)
        self.project_button.setEnabled(not active and idle and not self.performances.pending)
        for widget, requirement, tooltip in self.live_widgets:
            enabled = {
                'launch': launchable and not active and idle,
                'close': active and idle,
                'create': state.playback and state.ready and idle and not state.running,
                'map': state.connection == 'connected' and idle,
                'control': reach and state.playback and state.ready and idle,
                'camera': state.ready and idle,
                'readback': state.connection == 'connected' and bool(state.map_name) and idle,
                'blend': reach and state.playback and state.ready and idle and bool(self.debug.values['blend_screen']),
                'speed': state.connection == 'connected' and idle,
                'stop': state.connection == 'connected' and (state.running or state.preview or any(a in {'run', 'preview'} for _, _, a in self.live_actions)) and not self._closing,
                'remove': state.connection == 'connected' and (state.preview or state.running) and idle,
            }[requirement]
            widget.setEnabled(enabled)
            reason = ('This game currently supports offline editing.' if not launchable else
                      'This control currently requires Reach.' if not reach and requirement in {'control', 'blend'} else
                      game_support.PREVIEW_REASON if self.project.game == 'halo2' and requirement in {'create', 'remove', 'stop'} else
                      'Close the current Mantini-owned TagTest before launching another.' if requirement == 'launch' and active else
                      'Wait for the current operation to finish.' if not idle else
                      PENDING if not state.ready else
                      'Stop the current task set before creating another preview.' if requirement == 'create' and state.running else
                      'Create a preview or run a task set first.')
            widget.setToolTip(tooltip if enabled else tooltip + '\n' + reason)
        if state.pid:
            self.map_label.setText('Map: ' + (Path(state.map_name).stem or 'loading…'))
            self.map_label.setToolTip(state.map_name or 'Waiting for the loaded scenario')
        else:
            self.map_label.setText('Map: ' + (Path(self.item.scenario.replace('\\', '/')).stem or '—'))
            self.map_label.setToolTip('Selected scenario: ' + (self.item.scenario or 'choose in Map Setup'))
        if state.status != self._live_status:
            if state.pid or self._live_status:
                self.status.setText(state.status)
            self._live_status = state.status
        for slider, spin in self.speed_widgets:
            if not slider.isSliderDown() and not spin.hasFocus():
                blocked(slider, 'setValue', round(state.speed * 100))
                blocked(spin, 'setValue', state.speed)
        self.debug.tick(state)
        self.playlist.tick(state)
        self.simple.tick(state,idle)

    def fill_projects(self):
        self.project_combo.blockSignals(True)
        self.project_combo.clear()
        self.project_combo.addItem('Select a project…', None)
        for p in self.projects:
            self.project_combo.addItem(f'{p.label} · {GAMES[p.game]}', p)
        self.project_combo.setCurrentIndex(self.projects.index(self.project) + 1 if self.project in self.projects else 0)
        self.project_combo.blockSignals(False)

    def select_project(self, index):
        project = self.project_combo.itemData(index)
        if project != self.project:
            if not self.playlist.may_discard():
                self.fill_projects()
                return
            if not self.performances.may_discard():
                self.fill_projects()
                return
            self.performances.release()
            self.playlist.reset()
        self.project = project
        self.character_info = None
        self.simple.metadata()
        self.debug.metadata()
        self.animations.clear()
        self._metadata_generation += 1
        self.refresh_library()

    def project_setup(self):
        if self.live_actions or self.live.state.busy or self.live.state.pid and self.live.state.connection not in {'offline', 'closed', 'exited', 'error'}:
            self.error('Close this Mantini-owned TagTest before changing the project configuration.')
            return
        dialog = ProjectDialog(self, self.project)
        while dialog.exec():
            try:
                p = dialog.project()
            except ValueError as exc:
                self.error(exc)
                continue
            if p != self.project:
                if not self.playlist.may_discard(): return
                if not self.performances.may_discard():
                    return
                self.performances.release()
                self.playlist.reset()
            if self.project in self.projects:
                self.projects[self.projects.index(self.project)] = p
            elif p not in self.projects:
                self.projects.append(p)
            self.project = p
            self.fill_projects()
            self.select_project(self.project_combo.currentIndex())
            break

    def map_setup(self):
        previous_points = {key: self.setup.get(key) for key in ('origin', 'destination')}
        applied = False
        dialog = QDialog(self)
        dialog.setWindowTitle('Map Setup')
        dialog.resize(670, 150)
        layout = QFormLayout(dialog)
        field = PathField('Scenario associated with this task set. Selecting it does not launch or reset a tool.', 'scenario', lambda: self.project)
        field.setText(self.item.scenario)
        field.searchRequested.connect(lambda: self.search_tag(field, 'scenario'))
        layout.addRow('Scenario:', field)
        offset_x, offset_y = QDoubleSpinBox(), QDoubleSpinBox()
        for spin in (offset_x, offset_y):
            spin.setRange(-100000, 100000)
            spin.setDecimals(5)
            spin.setToolTip('Per-scenario Bonobo map-origin offset, in game units. Added to manual points and squad starts on the next preview/job. Camera, scenario and object-relative points keep their own reference frames. Saved in the project’s map-origin profiles.')
        def load_offset():
            try:
                profiles = mantini_spatial.profiles(self.project.root) if self.project else {}
                value = profiles.get(mantini_spatial.scenario_key(field.text()), (0, 0))
                offset_x.setValue(value[0])
                offset_y.setValue(value[1])
            except (OSError, ValueError) as exc:
                self.error(exc)
        load_offset()
        field.changed.connect(load_offset)
        layout.addRow('Map Origin XY:', row(offset_x, offset_y))
        offset_x.setEnabled(self.project is not None)
        offset_y.setEnabled(self.project is not None)
        def edit_point(key):
            self.edit_spawn_point(key, scenario=field.text(), origin_offset=(offset_x.value(), offset_y.value()))
        layout.addRow(row(button('Edit Origin…', lambda: edit_point('origin'), 'Choose the User Squad spawn point using this scenario and origin offset.'),
                          button('Destination…', lambda: edit_point('destination'), 'Choose the task destination using this scenario and origin offset.')))
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addRow(buttons)
        if dialog.exec():
            try:
                scenario = mantini_spatial.scenario_key(field.text())
                if self.project and scenario:
                    value = (offset_x.value(), offset_y.value())
                    if value != mantini_spatial.profiles(self.project.root).get(scenario, (0, 0)):
                        mantini_spatial.save_origin(self.project.root, scenario, value)
                self.change('Map setup', scenario=scenario)
                applied = True
            except (OSError, ValueError) as exc:
                self.error(exc)
        if not applied:
            for key, value in previous_points.items():
                if value is None:
                    self.setup.pop(key, None)
                else:
                    self.setup[key] = value

    def setup_change(self, key, value):
        previous = self.setup.get(key)
        self.setup[key] = value
        if key == 'character' and previous != value:
            self._metadata_generation += 1
            self.character_info = None
            self.debug.metadata()
            self.animations.clear()
            self.simple.metadata()
        self.render_setup()
        if key == 'character' and getattr(self,'mode','advanced') == 'simple':
            self.simple.ensure_metadata()

    def render_setup(self):
        authored = self.project is not None and self.project.game in {'halo3', 'halo3odst'}
        for key, label, widget in getattr(self, 'setup_rows', []):
            visible = authored if key == 'scenario_squad' else not authored or key == 'character'
            label.setVisible(visible)
            widget.setVisible(visible)
            if key == 'character':
                widget.setEnabled(not authored)
                if authored: widget.setToolTip('Character metadata comes from the selected scenario squad. Change its loadout in the scenario editor.')
        for key, widgets in self.setup_fields.items():
            value = self.setup.get(key, True if key == 'weapon_up' else ('default' if key == 'team' else ''))
            for widget in widgets:
                if isinstance(widget, PathField):
                    widget.setText(value)
                elif isinstance(widget, QComboBox):
                    blocked(widget, 'setCurrentText', value)
                else:
                    blocked(widget, 'setChecked', value)

    def search_tag(self, field, suffix):
        if not self.project:
            self.error('Select a project first.')
            return
        project = self.project
        self.status.setText('Searching tags…')
        def finish(paths, error):
            if project != self.project:
                return
            if error:
                self.error(error)
                return
            self.status.setText(f'{len(paths)} {suffix} tags')
            dialog = TagSearch(self, 'Find ' + suffix, paths)
            if dialog.exec() and dialog.value():
                field.setText(dialog.value())
                field.changed.emit(dialog.value())
        self.work.submit(lambda: sorted(p.relative_to(project.tags_root).as_posix() for p in project.tags_root.rglob('*.' + suffix) if p.is_file()), finish)

    def read_character(self):
        if not self.project or not self.setup.get('character'):
            self.error('Select a project and character tag first.')
            return
        self._metadata_generation += 1
        generation = self._metadata_generation
        project, character = self.project, self.setup['character']
        self.simple.reading = True
        self.simple.refresh()
        self.status.setText('Reading character tags…')
        def finish(info, error):
            if generation != self._metadata_generation:
                return
            if error:
                self.simple.reading = False
                self.simple.refresh()
                self.error(error)
                return
            self.character_info = info
            self.simple.metadata(info)
            self.debug.metadata(info)
            self.animations.clear()
            self.animations.addItems(info.animations)
            for combo in self.setup_fields['variant']:
                combo.blockSignals(True)
                combo.clear()
                combo.addItem('')
                combo.addItems(info.variants)
                combo.setCurrentText(self.setup.get('variant', ''))
                combo.blockSignals(False)
            self.status.setText(f'{len(info.animations)} animations · {len(info.variants)} variants')
        self.work.submit(lambda: remote_mantini.read_character(project.tags_root, character, game=project.game), finish)

    def refresh_library(self, *_, select_path=None):
        if not hasattr(self, 'status'):
            return
        if select_path is None:
            select_path = next((listing.currentItem().data(Qt.ItemDataRole.UserRole)
                for listing, _ in self.lists if listing.currentItem()), None)
        project = self.project
        self._library_generation += 1
        generation = self._library_generation
        self.library_rows, self.library_errors = [], []
        self.fill_library()
        if not project:
            self.status.setText('Ready — select a project or open a preset')
            return
        self.status.setText('Reading Mantini library…')
        def finish(result, error):
            if self.project != project or generation != self._library_generation or self._closing:
                return
            if error:
                self.error(error)
                return
            self.library_rows, self.library_errors = result
            self.fill_library(select_path=select_path)
            suffix = '' if self.live.state.pid else ' · Offline'
            self.status.setText(f'{len(self.library_rows)} presets · {len(self.library_errors)} import errors' + suffix)
        self.work.submit(lambda: document.library(project.root), finish)

    def fill_library(self, select_path=None):
        for listing, search in self.lists:
            selected = listing.currentItem()
            previous = str(select_path) if select_path else selected.data(Qt.ItemDataRole.UserRole) if selected else None
            listing.clear()
            for path, preset in self.library_rows:
                scope = exchange.scope_for_path(self.project, path)
                label = preset.name + (f'  [{preset.category}]' if preset.category else '') + f'  · {scope}'
                item = QListWidgetItem(label)
                item.setData(Qt.ItemDataRole.UserRole, str(path))
                item.setData(Qt.ItemDataRole.UserRole + 1, scope)
                item.setToolTip(f'{path}\n{len(preset.tasks)} tasks; {len(preset.squads)} squads; {len(preset.points)} points\nDouble-click to load.')
                listing.addItem(item)
                if str(path) == previous:
                    listing.setCurrentItem(item)
            self.filter_library(listing, search.text())

    @staticmethod
    def filter_library(listing, text):
        for index in range(listing.count()):
            item = listing.item(index)
            item.setHidden(text.casefold() not in item.text().casefold())

    def open_library_item(self, item):
        if item:
            self.open_path(item.data(Qt.ItemDataRole.UserRole))

    def open_file(self):
        path, _ = QFileDialog.getOpenFileName(self, 'Open Mantini preset', self.library_directory(), 'Mantini presets (*.xml *.json)')
        if path:
            self.open_path(path)

    def open_path(self, path):
        try:
            if Path(path).suffix.lower() == '.json':
                import json
                with Path(path).open('rb') as stream: raw = stream.read(tasks.MAX_FILE_BYTES+1)
                data = json.loads(raw) if len(raw) <= tasks.MAX_FILE_BYTES else None
                if isinstance(data, dict) and data.get('format') == 'foundry-mantini-playlist':
                    opened = self.playlist.open_path(path)
                    if opened:
                        self.set_mode('advanced'); self.tabs.setCurrentIndex(1)
                    return opened
            item = tasks.read(path)
            if not self.may_discard():
                return False
            self.item, self.file_path = item, Path(path)
            self.active_task = 0
            self.undo.clear()
            self.render()
            self.render_arguments()
            self.status.setText(f'Loaded {item.name} · {len(item.tasks)} tasks · {len(item.import_notes)} import notes')
            return True
        except (OSError, ValueError, TypeError) as exc:
            self.error(exc)
            return False

    def library_directory(self):
        return str(Path(self.project.root) / 'user/all/mantini') if self.project else str(Path.home())

    def export_xml(self, *_, kind='TASKS', personal=False):
        exchange_ui.write_editor(self, kind, personal)

    def bonobo_libraries(self, *_, kind='TASKS'):
        if not self.project:
            self.error('Select a project before browsing Bonobo libraries.')
            return
        exchange_ui.LibraryDialog(self, kind).exec()

    def publish_selected(self, listing, destination):
        selected = listing.currentItem()
        path = selected.data(Qt.ItemDataRole.UserRole) if selected else None
        try:
            entry = exchange.entry_for_path(self.project, path)
            exchange_ui.transfer(self, entry, destination)
        except (OSError, ValueError) as exc:
            self.error(exc)

    def new(self):
        if self.may_discard():
            self.item, self.file_path = document.new_document(), None
            self.undo.clear()
            self.active_task = 0
            self.render()
            self.render_arguments()

    def duplicate_job(self):
        if not self.may_discard():
            return
        self.item = replace(self.item, name=self.item.name + ' Copy', source='')
        self.file_path = None
        self.undo.clear()
        self.undo.resetClean()
        self.render()

    def performance_active(self):
        return getattr(self, 'mode', 'advanced') == 'advanced' and hasattr(self, 'tabs') and self.tabs.currentIndex() == 5

    def playlist_active(self):
        return getattr(self, 'mode', 'advanced') == 'advanced' and hasattr(self, 'tabs') and self.tabs.currentIndex() == 1

    def update_undo_actions(self, *_):
        active = self.performance_active() or self.playlist_active()
        self.undo_action.setEnabled(not active and self.undo.canUndo())
        self.redo_action.setEnabled(not active and self.undo.canRedo())
        for action in (self.undo_action, self.redo_action):
            action.setToolTip('Use the playlist’s Undo and Redo controls.' if self.playlist_active() else 'Performance draft undo/redo is not available yet; Discard Changes reloads the saved scenario.' if active else 'Undo or redo a task-set edit.')

    def save_active(self, *_, copy=False):
        if self.playlist_active():
            return self.playlist.save(copy)
        if self.performance_active():
            if not self.performances.state:
                self.performances.status.setText('Open a performance scenario first.')
                return False
            return self.performances.save_copy() if copy else self.performances.save()
        return self.save(copy)

    def save(self, save_as=False):
        self.flush_editor()
        path = self.file_path
        if save_as or path is None or path.suffix.lower() != '.json':
            initial = str(path.with_suffix('.json')) if path else str(Path(self.library_directory()) / 'foundry' / (self.item.name + '.json'))
            selected, _ = QFileDialog.getSaveFileName(self, 'Save Mantini preset', initial, 'Foundry Mantini (*.json)')
            if not selected:
                return False
            path = Path(selected)
            if not path.suffix:
                path = path.with_suffix('.json')
        try:
            saved = document.save_file(path, self.item)
            self.file_path = path
            # source is provenance, not an edit; undo snapshots retain all payload fields.
            self.item = saved
            self.undo.setClean()
            self.title()
            self.status.setText('Saved ' + str(path))
            self.refresh_library()
            return True
        except (OSError, ValueError) as exc:
            self.error(exc)
            return False

    def may_discard(self):
        self.flush_editor()
        if self.undo.isClean():
            return True
        result = QMessageBox.question(self, 'Unsaved changes', f'Save changes to {self.item.name}?',
            QMessageBox.StandardButton.Save | QMessageBox.StandardButton.Discard | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Save)
        if result == QMessageBox.StandardButton.Save:
            return self.save()
        return result == QMessageBox.StandardButton.Discard

    def change(self, label, **changes):
        if self._rendering:
            return
        after = replace(self.item, **changes)
        if after != self.item:
            self.undo.push(Change(self, after, label))

    def add_task(self, *_):
        item = self.task_types.currentItem()
        if item:
            self.append_task(tasks.Task(kind=item.data(Qt.ItemDataRole.UserRole)))

    def append_task(self, task):
        if len(self.item.tasks) >= tasks.MAX_TASKS:
            self.error(f'A task set supports up to {tasks.MAX_TASKS} tasks.')
            return
        self.active_task = len(self.item.tasks)
        self.change('Add task', tasks=self.item.tasks + (task,))
        self.render_arguments()

    def add_animation(self, *_):
        item = self.animations.currentItem()
        if item and self.character_info:
            self.append_task(tasks.Task('ANIMATION', animation=item.text(), graph=self.character_info.graph))
            self.tabs.setCurrentIndex(2)

    def duplicate_task(self):
        if not self.item.tasks:
            return
        rows = list(self.item.tasks)
        rows.insert(self.active_task + 1, rows[self.active_task])
        if len(rows) <= tasks.MAX_TASKS:
            self.active_task += 1
            self.change('Duplicate task', tasks=tuple(rows), loop_start=self.item.loop_start + (self.active_task <= self.item.loop_start))
            self.render_arguments()

    def remove_task(self):
        if not self.item.tasks:
            return
        rows = list(self.item.tasks)
        index = self.active_task
        del rows[index]
        loop = self.item.loop_start - (index < self.item.loop_start)
        self.active_task = min(index, max(0, len(rows) - 1))
        self.change('Remove task', tasks=tuple(rows), loop_start=max(0, min(loop, len(rows) - 1)))
        self.render_arguments()

    def move_task(self, direction):
        target = self.active_task + direction
        if not 0 <= target < len(self.item.tasks):
            return
        rows = list(self.item.tasks)
        rows[self.active_task], rows[target] = rows[target], rows[self.active_task]
        loop = self.item.loop_start
        if loop == self.active_task:
            loop = target
        elif loop == target:
            loop = self.active_task
        self.active_task = target
        self.change('Move task', tasks=tuple(rows), loop_start=loop)
        self.render_arguments()

    def set_loop_start(self):
        if self.item.tasks:
            self.change('Set loop start', loop_start=self.active_task)

    def select_task(self, index):
        if not self._rendering and index >= 0:
            self.active_task = index
            self.render_arguments()

    def task_change(self, index, name, value):
        rows = list(self.item.tasks)
        if index < len(rows):
            rows[index] = replace(rows[index], **{name: value})
            self.change('Edit task ' + name.replace('_', ' '), tasks=tuple(rows))

    def argument_fields(self, task):
        if self.all_arguments.isChecked():
            return [f.name for f in fields(task) if f.name not in {'kind', 'legacy_xml'}]
        result = ['target'] if task.kind not in {'WAIT', 'PRINT', 'UNSUPPORTED'} else []
        if task.kind == 'WAIT': result += ['ticks']
        if task.kind in tasks.ANIMATION_TASKS: result += ['animation', 'graph']
        if task.kind in tasks.POINT_TASKS: result += ['point', 'facing']
        if task.kind in tasks.BOOL_TASKS: result += ['enabled']
        if task.kind in tasks.TEXT_TASKS or task.kind in tasks.ACTION_TASKS or task.kind in {'MOVEMENT_MODE', 'GO_TO_POSTURE', 'EQUIPMENT_PROFILE','GO_TO','GO_BY','BOARD_VEHICLE'}: result += ['value']
        if task.kind in {'USE_EQUIPMENT','EQUIPMENT_POINT','EQUIPMENT_TARGET'}: result += ['enabled']
        if task.kind in tasks.VEHICLE_ACTOR_TASKS: result += ['vehicle']
        if task.kind in tasks.SEAT_TASKS: result += ['seat']
        if task.kind in {'SEE_SQUAD', 'SHOOT_SQUAD', 'ACTION_SQUAD'}: result += ['other']
        if task.kind in {'SET_OBJECTIVE', 'SET_TASK'}: result += ['objective', 'scenario_task']
        if task.kind in tasks.MOVEMENT_TASKS: result += ['tolerance', 'direction', 'distance', 'facing_angle']
        if task.kind in tasks.ACTION_TASKS or task.kind in {'SHIELD', 'COMBAT_STATUS'}: result += ['number']
        if task.kind in tasks.THREADED_TASKS: result += ['wait', 'timeout_ticks']
        if task.kind == 'SCRIPT': result += ['script', 'script_each']
        return list(dict.fromkeys(result + ['note']))

    def render_arguments(self, *_):
        while self.argument_form.rowCount():
            self.argument_form.removeRow(0)
        if not self.item.tasks:
            return
        self.active_task = min(self.active_task, len(self.item.tasks) - 1)
        index, task = self.active_task, self.item.tasks[self.active_task]
        title = QLabel(tasks.TASK_LABELS[task.kind])
        title.setWordWrap(True)
        title.setToolTip(task_description(task.kind, tasks.TASK_LABELS[task.kind]))
        self.argument_form.addRow(title)
        for name in self.argument_fields(task):
            value = getattr(task, name)
            label = ('Boarding Seat' if name=='value' and task.kind=='BOARD_VEHICLE' else
                     'Destination Seat' if name=='seat' and task.kind=='BOARD_VEHICLE' else
                     'Near-goal Throttle' if name=='value' and task.kind in {'GO_TO','GO_BY'} else
                     'Wait for Equipment Ready' if name=='enabled' and task.kind in {'USE_EQUIPMENT','EQUIPMENT_POINT','EQUIPMENT_TARGET'} else
                     name.replace('_',' ').title())
            if resources.supports(task, name):
                self.argument_form.addRow(label + ':', TaskChoice(self, index, task, name))
                continue
            if name == 'graph':
                editor = PathField('Optional animation graph requirement. Choosing an animation through Search assigns its character graph.', 'model_animation_graph', lambda: self.project)
                editor.setText(value)
                editor.searchRequested.connect(lambda e=editor: self.search_tag(e, 'model_animation_graph'))
                editor.changed.connect(lambda text, n=name: self.task_change(index, n, text))
                self.argument_form.addRow('Graph:', editor)
                continue
            if name in {'script', 'start_script', 'end_script'}:
                editor = QPlainTextEdit(value)
                editor.setFixedHeight(100)
                editor.setToolTip('HaloScript text saved with the task. Importing and editing never executes it.')
                editor.textChanged.connect(lambda e=editor, n=name: self.task_change(index, n, e.toPlainText()))
                self.argument_form.addRow(name.replace('_', ' ').title(), editor)
                continue
            editor = scalar_editor(value)
            editor.setToolTip(task_description(task.kind, tasks.TASK_LABELS[task.kind]) + '\nField: ' + name.replace('_', ' '))
            if name=='value' and task.kind in {'GO_TO','GO_BY'}:
                editor.setToolTip('Optional native throttle attenuation near the goal. Leave empty for the engine default. This is separate from the arrival-distance check.')
            elif name=='enabled' and task.kind in {'USE_EQUIPMENT','EQUIPMENT_POINT','EQUIPMENT_TARGET'}:
                editor.setToolTip('Wait for active equipment to finish and recharge before using it. The task timeout includes this wait. Uncheck to report unavailable equipment immediately. Stop Tasks cancels the pending activation.')
            callback = lambda n=name, e=editor: self.task_change(index, n, scalar_value(e))
            if isinstance(editor, QCheckBox):
                editor.clicked.connect(lambda _=False, fn=callback: fn())
            else:
                editor.editingFinished.connect(callback)
            self.argument_form.addRow(label + ':', editor)

    def render(self):
        self._rendering = True
        blocked(self.name, 'setText', self.item.name)
        blocked(self.category, 'setText', self.item.category)
        self.simple.refresh()
        for loop, reset in self.loop_controls:
            blocked(loop, 'setChecked', self.item.loop)
            blocked(reset, 'setChecked', self.item.reset_position)
        for count in self.count_controls:
            blocked(count, 'setValue', self.item.main_count)
        self.sequence.clear()
        for index, task in enumerate(self.item.tasks):
            marker = '↻ ' if index == self.item.loop_start else ''
            item = QListWidgetItem(f'{index+1:02d}   {marker}{task.label}')
            item.setToolTip(task_description(task.kind, tasks.TASK_LABELS[task.kind]) + ('\n' + task.note if task.note else ''))
            self.sequence.addItem(item)
        self.active_task = max(0, min(self.active_task, len(self.item.tasks) - 1))
        self.sequence.setCurrentRow(self.active_task if self.item.tasks else -1)
        for kind in ('squads', 'points'):
            tree = getattr(self, kind + '_tree')
            tree.clear()
            for value in getattr(self.item, kind):
                if kind == 'squads':
                    columns = [value.name, value.character, f'{value.count} actor(s) · {value.team}']
                else:
                    columns = [value.name, f'{value.x:g}, {value.y:g}, {value.z:g}', value.space]
                tree.addTopLevelItem(QTreeWidgetItem(columns))
        self.map_label.setText('Map: ' + (Path(self.item.scenario.replace('\\', '/')).stem if self.item.scenario else '—'))
        self.render_setup()
        self._rendering = False
        self.title()

    def edit_definition(self, kind, new=False):
        rows = list(getattr(self.item, kind))
        tree = getattr(self, kind + '_tree')
        index = tree.indexOfTopLevelItem(tree.currentItem())
        if not new and index < 0:
            return
        value = (tasks.Squad('New Squad') if kind == 'squads' else tasks.NamedPoint('new_set/point')) if new else rows[index]
        dialog = DefinitionDialog(self, value)
        while dialog.exec():
            try:
                value = dialog.result_value()
                if any(r.name == value.name for i, r in enumerate(rows) if new or i != index):
                    raise ValueError('Definition names must be unique.')
                if new:
                    rows.append(value)
                else:
                    rows[index] = value
                self.change('Edit ' + kind, **{kind: tuple(rows)})
                self.render_arguments()
                break
            except ValueError as exc:
                self.error(exc)

    def remove_definition(self, kind):
        tree = getattr(self, kind + '_tree')
        index = tree.indexOfTopLevelItem(tree.currentItem())
        if index >= 0:
            rows = list(getattr(self.item, kind))
            del rows[index]
            self.change('Remove definition', **{kind: tuple(rows)})
            self.render_arguments()

    def import_definitions(self, kind):
        path, _ = QFileDialog.getOpenFileName(self, 'Import ' + kind, self.library_directory(), 'Mantini definitions (*.xml *.json)')
        if not path:
            return
        try:
            library_kind = 'SQUADS' if kind == 'squads' else 'POINTS'
            try:
                imported = exchange.import_definitions(self.item, path, library_kind)
            except ValueError as exc:
                if 'enable Replace Matching Definitions' not in str(exc):
                    raise
                if QMessageBox.question(self, 'Replace matching definitions?', str(exc),
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                    QMessageBox.StandardButton.Cancel) != QMessageBox.StandardButton.Yes:
                    return
                imported = exchange.import_definitions(self.item, path, library_kind, overwrite=True)
            self.change('Import definitions', points=imported.points, squads=imported.squads)
            self.render_arguments()
        except (OSError, ValueError) as exc:
            self.error(exc)

    def details(self):
        notes = '\n'.join(self.item.import_notes)
        unsupported = [f'{i+1}. {task.label}' for i, task in enumerate(self.item.tasks) if task.kind == 'UNSUPPORTED']
        try:
            self.item.validate()
            validation = 'Document validation passed.'
        except ValueError as exc:
            validation = str(exc)
        self.message('Preset Details', f'{self.item.name}\n{len(self.item.tasks)} tasks · {len(self.item.squads)} squads · {len(self.item.points)} points\n\n{validation}\n\n{self.item.description}\n\n{notes}\n' + '\n'.join(unsupported))

    def set_theme(self, theme, *_):
        self.theme = theme if theme in {'light', 'dark'} else 'light'
        apply_theme(QApplication.instance(), self.theme)
        self.theme_actions[self.theme].setChecked(True)

    def set_mode(self, mode, *_args, resize=True):
        self.flush_editor()
        mode = mode if mode in {'simple', 'advanced'} else 'advanced'
        self.mode = mode
        self.update_undo_actions()
        self.views.setCurrentIndex(0 if mode == 'simple' else 1)
        self.mode_actions[mode].setChecked(True)
        if resize:
            self.resize(900, 820) if mode == 'simple' else self.resize(1460, 900)
        self.render_arguments()
        if mode == 'simple':
            self.simple.ensure_metadata()

    def title(self, *_):
        self.setWindowTitle(f'Mantini — {self.item.name}' + ('' if self.undo.isClean() else ' *'))

    @staticmethod
    def flush_editor():
        # Ctrl+S and window-close can occur while an editor still has focus.
        # Commit editingFinished values before saving or asking about changes.
        focused = QApplication.focusWidget()
        if focused:
            focused.clearFocus()

    def message(self, title, text):
        QMessageBox.information(self, title, text.strip())

    def error(self, error):
        self.status.setText(str(error))
        QMessageBox.warning(self, 'Mantini', str(error))

    def closeEvent(self, event):
        if self._closing and not self._close_ready:
            event.ignore()
            return
        if not self._closing and not self.may_discard():
            event.ignore()
            return
        if not self._closing and not self.performances.may_discard():
            event.ignore()
            return
        if not self._closing and not self.playlist.may_discard():
            event.ignore()
            return
        self.settings.remember_projects(self.projects)
        self.settings.values.update(theme=self.theme, mode=self.mode, setup=self.setup,
            simple_action=self.simple.action.currentData(), simple_loop_seconds=self.simple.seconds.value(),
            ai_ignore_player=self.ai_ignore_player,
            auto_debug=self.debug.auto, animation_debug_expanded=self.debug.expanded,
            active_tab=self.tabs.currentIndex(), camera_choice=self.camera_choice,
            project=self.project.root if self.project else '', project_config=asdict(self.project) if self.project else None,
            geometry=bytes(self.saveGeometry().toBase64()).decode())
        try:
            self.settings.save()
        except OSError as exc:
            self.error(f'Could not save preferences: {exc}')
            event.ignore()
            return
        if not self._close_ready:
            self._closing = True
            self.debug.close()
            self.status.setText('Removing Mantini preview and disconnecting; TagTest will stay open…')
            self.live_action('shutdown')
            event.ignore()
            return
        self.live_timer.stop()
        self.live.finish()
        self.performances.finish()
        self.work.close()
        event.accept()


