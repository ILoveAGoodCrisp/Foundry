"""Searchable contextual values and tag/live marker browsing."""
from dataclasses import replace

from PySide6.QtCore import Qt, Signal, QTimer
from PySide6.QtWidgets import (QComboBox, QCompleter, QDialog, QDialogButtonBox,
    QHBoxLayout, QLabel, QLineEdit, QListWidget, QListWidgetItem, QVBoxLayout, QWidget)
from shiboken6 import isValid

from mantini_core import mantini_references, mantini_spatial
from . import resources
from .widgets import button, row


class EditableChoice(QComboBox):
    def __init__(self, value, choices=()):
        super().__init__()
        self.setEditable(True)
        self.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.setMinimumContentsLength(9)
        self.addItems(choices)
        self.setEditText(value)
        self.completer().setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        self.completer().setFilterMode(Qt.MatchFlag.MatchContains)
    def text(self): return self.currentText()
    def setText(self, value): self.setEditText(value)


class SearchChoices(QDialog):
    def __init__(self, parent, title, values):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(650, 480)
        layout = QVBoxLayout(self)
        self.search = QLineEdit()
        self.search.setPlaceholderText('Filter…')
        self.list = QListWidget()
        layout.addWidget(self.search)
        layout.addWidget(self.list)
        self.status = QLabel()
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)
        self.list.itemDoubleClicked.connect(self.accept)
        self.list.currentRowChanged.connect(lambda _: self.buttons.button(QDialogButtonBox.StandardButton.Ok).setEnabled(self.value() is not None))
        self.search.textChanged.connect(self.filter)
        self.fill(values)

    def fill(self, values):
        self.list.clear()
        for value in dict.fromkeys(values):
            item = QListWidgetItem(value or '(None / Object Root)')
            item.setData(Qt.ItemDataRole.UserRole, value)
            self.list.addItem(item)
        self.filter(self.search.text())
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setEnabled(False)

    def filter(self, text):
        for index in range(self.list.count()):
            item = self.list.item(index)
            item.setHidden(text.casefold() not in item.text().casefold())
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setEnabled(self.value() is not None)

    def value(self):
        item = self.list.currentItem()
        return item.data(Qt.ItemDataRole.UserRole) if item and not item.isHidden() else None

    def accept(self):
        if self.value() is not None:
            super().accept()


class TaskChoice(QWidget):
    def __init__(self, window, index, task, name):
        super().__init__()
        self.window, self.index, self.task, self.name = window, index, task, name
        self.payload = dict(values=resources.options(task, name, window.setup, window.item, window.character_info))
        if name == 'animation' and self.payload['values'] and window.character_info:
            self.payload['graph'] = window.character_info.graph
        self.combo = QComboBox()
        self.combo.setEditable(True)
        self.combo.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.combo.setMinimumContentsLength(9)
        self.combo.addItems(self.payload['values'])
        self.combo.setEditText(getattr(task, name))
        self.combo.completer().setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        self.combo.completer().setFilterMode(Qt.MatchFlag.MatchContains)
        self.combo.completer().setCompletionMode(QCompleter.CompletionMode.PopupCompletion)
        self.combo.setToolTip('Choose or type a value. Search reads the target character, vehicle or scenario; existing imported values are preserved. Changing a parent does not erase its dependent fields.')
        if task.kind == 'BOARD_VEHICLE' and name == 'value':
            self.combo.setToolTip('Optional boarding seat to approach before boarding the destination, such as warthog_b_d. Leave empty when already attached to the vehicle. Requires matching boarding animations and seat links; occupants removed by boarding must be vulnerable.')
        elif task.kind == 'BOARD_VEHICLE' and name == 'seat':
            self.combo.setToolTip('Destination seat after boarding, such as warthog_d. This differs from the approach seat. Wait for Completion verifies the actor actually occupies this seat.')
        self.combo.activated.connect(lambda _: self.commit(self.combo.currentText()))
        self.combo.lineEdit().editingFinished.connect(self.typed)
        self.find = button('⌕', self.search, 'Read and search resources for the current task and its selected target. Choosing an authored point imports its reference into this task set.')
        self.find.setFixedWidth(26)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.combo, 1)
        layout.addWidget(self.find)

    def typed(self):
        if self.combo.lineEdit().isModified():
            self.combo.lineEdit().setModified(False)
            self.commit(self.combo.currentText())

    def commit(self, value):
        resources.commit(self.window, self.index, self.name, value, self.payload)

    def search(self):
        window = self.window
        window.flush_editor()
        if not isValid(self): return
        project, setup, item = window.project, dict(window.setup), window.item
        task = item.tasks[self.index]
        self.find.setEnabled(False)
        def finished(result, error):
            if not isValid(self) or not self.isVisible() or window._closing:
                return
            self.find.setEnabled(True)
            if window.project != project or window.item != item or window.setup != setup:
                return
            if error:
                window.error(error)
                return
            self.payload = result
            text = self.combo.currentText()
            old = self.combo.blockSignals(True)
            self.combo.clear(); self.combo.addItems(result['values']); self.combo.setEditText(text)
            self.combo.blockSignals(old)
            dialog = SearchChoices(window, 'Choose ' + self.name.replace('_', ' '), result['values'])
            if not result['values']:
                dialog.status.setText('No matching resources were found. You can still type a value in the field.')
            if dialog.exec() and dialog.value() is not None and isValid(self):
                self.combo.setEditText(dialog.value())
                self.combo.lineEdit().setModified(False)
                self.commit(dialog.value())
        window.work.submit(lambda: resources.lookup(project, setup, item, task, self.name), finished)


class MarkerBrowser(SearchChoices):
    def __init__(self, window, parent, point, scenario):
        super().__init__(parent, 'Reference Markers', ())
        if point is None:
            raise ValueError('Choose an object-relative coordinate frame before browsing markers.')
        point.validate()
        self.window, self.point, self.project, self.scenario = window, point, window.project, scenario
        if self.project is None: raise ValueError('Select a project first.')
        self.pending, self.stamp, self.closed = None, None, False
        self.source = resources.marker_source(window.setup, window.item, point)
        self.tags = button('Read Tags', self.read_tags, 'Read the configured preview character/vehicle model without spawning. Actor index and inherited User Squad settings are respected.', enabled=bool(self.source))
        self.live = button('Read Live', self.read_live, 'Read the actual model of this reference in Mantini’s loaded Reach map. Use this after a runtime model change, or for Player and Scenario Object references.')
        self.layout().insertWidget(1, row(self.tags, self.live))
        self.search.setToolTip('Filter marker names. Object Root clears the marker. A live model can contain markers that are unavailable on the current variant; placement will report that.')
        self.timer = QTimer(self)
        self.timer.setInterval(100)
        self.timer.timeout.connect(self.tick)
        self.timer.start()
        if self.source: self.read_tags()
        else: self.read_live()

    def loaded(self, names, stamp=None):
        self.stamp = stamp
        self.fill(('', *names))
        self.status.setText(f'{len(names)} markers · ' + ('live reference' if stamp else 'configured model'))
        self.status.setToolTip(self.source if not stamp else self.scenario)

    def read_tags(self):
        if self.pending: return
        self.pending = 'tags'
        self.fill(())
        self.stamp = None
        self.status.setText('Reading model markers…')
        def finished(names, error):
            if self.closed: return
            self.pending = None
            if error: self.status.setText(str(error))
            else: self.loaded(names)
        self.window.work.submit(lambda: mantini_references.markers(self.project.tags_root, self.source, game=self.project.game), finished)

    def read_live(self):
        if self.pending: return
        if self.project.game != 'reach' or not self.window.live.state.playback or not self.window.live.state.ready or self.project != self.window.live.project:
            self.status.setText('Launch this scenario in Mantini’s Reach TagTest before reading the live reference.')
            return
        self.fill(())
        self.stamp = None
        self.status.setText('Reading live reference markers…')
        self.pending = self.window.live.submit('markers', self.project, self.scenario, self.point)

    def tick(self):
        if self.closed: return
        if self.pending is not None and self.pending != 'tags' and self.pending.done():
            future, self.pending = self.pending, None
            try: self.loaded(*future.result())
            except Exception as exc: self.status.setText(str(exc))
        state = self.window.live.state
        self.tags.setEnabled(not self.pending and bool(self.source))
        self.live.setEnabled(self.project.game == 'reach' and not self.pending and state.playback and state.ready and not state.busy and self.project == self.window.live.project
            and mantini_spatial.scenario_key(state.map_name) == mantini_spatial.scenario_key(self.scenario))
        if self.stamp and (state.connection != 'connected' or not state.ready or (state.pid, state.debug_epoch) != self.stamp[:2]):
            self.stamp = None
            self.fill(())
            self.status.setText('Connection or map changed. Read Live again.')

    def accept(self):
        self.tick()
        if not self.pending:
            super().accept()

    def done(self, result):
        self.closed = True
        self.timer.stop()
        if self.pending is not None and self.pending != 'tags': self.pending.cancel()
        super().done(result)


class MarkerField(QWidget):
    editingFinished = Signal()

    def __init__(self, window, reference, scenario, value=''):
        super().__init__()
        self.window, self.reference, self.scenario = window, reference, scenario
        self.edit = QLineEdit(value)
        self.edit.setToolTip('Optional marker on the reference model. Empty uses its root. Browse can read preview tags offline or the actual live reference model.')
        self.edit.editingFinished.connect(self.editingFinished.emit)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.edit)
        browse = button('⌕', self.browse, 'Search reference markers from configured tags or the live model.')
        browse.setFixedWidth(26)
        layout.addWidget(browse)

    def text(self): return self.edit.text()
    def setText(self, value): self.edit.setText(value)

    def browse(self):
        try:
            dialog = MarkerBrowser(self.window, self.parentWidget().window(), self.reference(), self.scenario())
            if dialog.exec() and dialog.value() is not None:
                self.setText(dialog.value())
                self.editingFinished.emit()
        except Exception as exc:
            self.window.error(exc)


class ReferenceField(QWidget):
    """Search squad aliases or authored object names using the chosen frame."""
    def __init__(self, window, space, scenario, value=''):
        super().__init__()
        self.owner, self.space, self.scenario = window, space, scenario
        self.edit = QLineEdit(value)
        self.edit.setToolTip('Preview references use a Mantini squad name. Scenario Object uses an authored object name. Player uses player 0 and needs no name.')
        self.search_button = button('⌕', self.search, 'Search preview squads, configured vehicles or named objects in the selected scenario.')
        self.search_button.setFixedWidth(26)
        layout = QHBoxLayout(self); layout.setContentsMargins(0,0,0,0)
        layout.addWidget(self.edit,1); layout.addWidget(self.search_button)

    def text(self): return self.edit.text()
    def setText(self,value): self.edit.setText(value)
    def setPlaceholderText(self,value): self.edit.setPlaceholderText(value)

    def search(self):
        window=self.owner
        project,setup,item,space,scenario=window.project,dict(window.setup),window.item,self.space(),self.scenario()
        self.search_button.setEnabled(False)
        def finished(values,error):
            if not isValid(self) or not self.isVisible() or window._closing: return
            self.search_button.setEnabled(True)
            if project!=window.project or space!=self.space() or scenario!=self.scenario() or setup!=window.setup or item!=window.item: return
            if error: window.error(error); return
            dialog=SearchChoices(self.parentWidget().window(),'Choose Reference',values)
            if not values: dialog.status.setText('No matching references found. Configure a preview squad or author named scenario objects first.')
            if dialog.exec() and dialog.value() is not None: self.setText(dialog.value())
        window.work.submit(lambda:resources.reference_options(project,setup,item,space,scenario),finished)
