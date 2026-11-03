"""Mantini2's three Simple actions, independent of the loaded task editor."""
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QComboBox, QDoubleSpinBox, QGroupBox, QLabel,
    QLineEdit, QListWidget, QSplitter, QStackedWidget, QVBoxLayout, QWidget)

from mantini_core import mantini_tasks as tasks
from .widgets import button, row


class SimpleActions(QGroupBox):
    def __init__(self, window):
        super().__init__('Action')
        self.owner = window
        self.info = self.context = None
        self.reading = False
        layout = QVBoxLayout(self)
        self.action = QComboBox()
        for label, key in (('Play Predefined Task Set','TASK_SET'), ('Play Animations','ANIMATION'), ('Loop Single Animation','LOOP')):
            self.action.addItem(label,key)
        self.action.setToolTip('Run a loaded task set, build an ordered animation sequence, or loop one animation for a chosen duration. Switching actions preserves the loaded task set.')
        layout.addWidget(self.action)
        self.pages = QStackedWidget()
        preset = QWidget(); preset_layout = QVBoxLayout(preset)
        preset_layout.setContentsMargins(0,0,0,0)
        library, self.presets = window.preset_list()
        preset_layout.addWidget(library,1)
        preset_layout.addWidget(button('Load Selected',lambda:window.open_library_item(self.presets.currentItem()),
            'Load the highlighted preset into the current job. Run Tasks executes the loaded job shown below.'))
        self.pages.addWidget(preset)

        sequence = QWidget(); sequence_layout = QVBoxLayout(sequence)
        sequence_layout.setContentsMargins(0,0,0,0)
        self.available, self.sequence_search, available_panel = self.catalog()
        available_panel.layout().addWidget(button('Add Selected',self.add,'Append the highlighted animation to the sequence. Repeated entries are allowed.'))
        self.available.itemDoubleClicked.connect(self.add)
        chosen = QWidget(); chosen_layout = QVBoxLayout(chosen)
        chosen_layout.setContentsMargins(0,0,0,0)
        chosen_layout.addWidget(QLabel('Selected Animations:'))
        self.selected = QListWidget()
        self.selected.setMinimumHeight(100)
        self.selected.setToolTip('Animations play from top to bottom. Double-click to remove an entry. This sequence does not replace the loaded task set.')
        self.selected.itemDoubleClicked.connect(self.remove)
        chosen_layout.addWidget(self.selected,1)
        chosen_layout.addWidget(row(button('Up',lambda:self.move(-1),'Move the selected animation earlier.'),
            button('Down',lambda:self.move(1),'Move the selected animation later.'),
            button('Remove',self.remove,'Remove the selected sequence entry.')))
        split = QSplitter(); split.addWidget(available_panel); split.addWidget(chosen)
        split.setChildrenCollapsible(False); split.setSizes([230,230])
        sequence_layout.addWidget(split,1)
        self.pages.addWidget(sequence)

        loop = QWidget(); loop_layout = QVBoxLayout(loop)
        loop_layout.setContentsMargins(0,0,0,0)
        self.single, self.single_search, single_panel = self.catalog()
        self.single.currentItemChanged.connect(self.refresh)
        loop_layout.addWidget(single_panel,1)
        self.seconds = QDoubleSpinBox()
        self.seconds.setRange(.1,600); self.seconds.setDecimals(2); self.seconds.setSingleStep(1)
        self.seconds.setSuffix(' s')
        seconds = window.settings.values.get('simple_loop_seconds',5.)
        self.seconds.setValue(seconds if type(seconds) in (int,float) else 5.)
        self.seconds.setToolTip('Loop this animation for 0.1–600 simulation seconds, then stop it. Game speed and pause affect this duration. Loop below repeats the entire timed segment.')
        loop_layout.addWidget(row(QLabel('Loop for:'),self.seconds))
        self.pages.addWidget(loop)
        layout.addWidget(self.pages,1)
        layout.addWidget(window.build_options())
        self.current = QLabel(); self.current.setWordWrap(True)
        layout.addWidget(self.current)
        self.run_button = window.live_button('Run Tasks',self.run,
            'Run the selected action using the current User Squad, map, Loop and Reset Position options. Animation previews retain the loaded task set.', 'create')
        self.run_button.setProperty('run',True)
        layout.addWidget(self.run_button)
        layout.addWidget(row(window.live_button('Load Map',window.load_map,'Stop the preview and load the scenario selected in Map Setup.','map'),
            window.live_button('Reset Map',lambda:window.load_map(True),'Reset the loaded map. Tasks do not resume automatically.','map')))
        self.action.setCurrentIndex(max(0,self.action.findData(window.settings.values.get('simple_action','TASK_SET'))))
        self.pages.setCurrentIndex(self.action.currentIndex())
        self.action.currentIndexChanged.connect(self.changed)
        self.refresh()

    def catalog(self):
        panel = QWidget(); layout = QVBoxLayout(panel); layout.setContentsMargins(0,0,0,0)
        search = QLineEdit(); search.setPlaceholderText('Search animations…')
        search.setToolTip('Filter animations from the current character graph. Refresh rereads its tags without launching the game.')
        layout.addWidget(row(search,button('Refresh',self.owner.read_character,'Read the selected character’s animation graph and variants.')))
        listing = QListWidget(); listing.setMinimumHeight(100)
        listing.setToolTip('Animations available in the selected character’s graph. In Play Animations, double-click to add to the sequence.')
        layout.addWidget(listing,1)
        search.textChanged.connect(lambda text:self.owner.filter_library(listing,text))
        return listing,search,panel

    def changed(self,index):
        self.owner.flush_editor()
        self.pages.setCurrentIndex(index)
        self.refresh()
        self.ensure_metadata()

    def ensure_metadata(self):
        if self.action.currentData() != 'TASK_SET' and self.info is None and not self.reading and self.owner.project and self.owner.setup.get('character'):
            self.owner.read_character()

    def context_key(self,character=None):
        project = self.owner.project
        character = self.owner.setup.get('character','') if character is None else character
        path = character.strip().strip('"').replace('\\','/')
        return project,str((project.tags_root/path).resolve()).casefold() if project else path.casefold()

    def metadata(self,info=None):
        context = self.context_key(info.character) if info else None
        if info is None or self.context != context:
            self.selected.clear()
        self.info, self.context, self.reading = info, context if info else None, False
        for listing,search in ((self.available,self.sequence_search),(self.single,self.single_search)):
            current = listing.currentItem().text() if listing.currentItem() else ''
            listing.blockSignals(True); listing.clear()
            if info: listing.addItems(info.animations)
            matches = listing.findItems(current,Qt.MatchFlag.MatchExactly)
            if matches: listing.setCurrentItem(matches[0])
            listing.blockSignals(False)
            self.owner.filter_library(listing,search.text())
        self.refresh()

    def add(self,*_):
        selected = self.available.currentItem()
        if selected is None or selected.isHidden(): return
        if self.selected.count() >= tasks.MAX_TASKS:
            self.owner.error(f'Use at most {tasks.MAX_TASKS} animations in a sequence.'); return
        self.selected.addItem(selected.text())
        self.selected.setCurrentRow(self.selected.count()-1)
        self.refresh()

    def remove(self,*_):
        index = self.selected.currentRow()
        if index>=0: self.selected.takeItem(index)
        self.refresh()

    def move(self,delta):
        index = self.selected.currentRow(); target = index+delta
        if 0<=index<self.selected.count() and 0<=target<self.selected.count():
            self.selected.insertItem(target,self.selected.takeItem(index))
            self.selected.setCurrentRow(target)

    def refresh(self,*_):
        action = self.action.currentData()
        if action=='TASK_SET':
            self.current.setText('Current: '+self.owner.item.name)
            self.current.setToolTip('Run Tasks executes this loaded job. Double-click a preset or use Load Selected to change it.')
            self.run_button.setText('Run Tasks')
        else:
            count = self.selected.count() if action=='ANIMATION' else int(self.single.currentItem() is not None)
            self.current.setText('Reading character tags…' if self.reading else f'Sequence: {count} animation(s)' if action=='ANIMATION' else
                'Selected: '+self.single.currentItem().text() if count else 'Select an animation')
            self.current.setToolTip('This animation preview is separate from the loaded task set. Stop Tasks cancels playback; Remove Preview removes its actors.')
            self.run_button.setText('Run Animations' if action=='ANIMATION' else 'Run Animation Loop')

    def selection_ready(self):
        if self.action.currentData()=='TASK_SET': return True
        if self.info is None or self.reading: return False
        return self.selected.count()>0 if self.action.currentData()=='ANIMATION' else self.single.currentItem() is not None

    def tick(self,state,idle):
        self.run_button.setEnabled(state.playback and state.ready and idle and not state.running and self.selection_ready())
        if not self.selection_ready():
            self.run_button.setToolTip('Read the character tags, then add animations to the sequence or select a single animation to loop.')

    def job(self):
        base = self.owner.item
        action = self.action.currentData()
        if action=='TASK_SET': return base
        if self.info is None or self.context!=self.context_key():
            raise ValueError('Refresh the current character’s tags before playing animations.')
        if action=='ANIMATION':
            names = tuple(self.selected.item(i).text() for i in range(self.selected.count()))
            rows = tuple(tasks.Task('ANIMATION',animation=name,graph=self.info.graph) for name in names)
        else:
            names = (self.single.currentItem().text(),) if self.single.currentItem() else ()
            rows = (tasks.Task('ANIMATION_LOOP',animation=names[0],graph=self.info.graph),
                tasks.Task('WAIT',ticks=round(self.seconds.value()*30)),tasks.Task('STOP_ANIMATION')) if names else ()
        if not names: raise ValueError('Select animations before running this action.')
        missing = [name for name in names if name not in self.info.animations]
        if missing: raise ValueError('These animations are no longer in the character graph: '+', '.join(missing[:4]))
        job = tasks.TaskSet('Play Animations' if action=='ANIMATION' else 'Loop Single Animation','Animation',rows,
            loop=base.loop,reset_position=base.reset_position,scenario=base.scenario,main_count=base.main_count,
            squads=base.squads,points=base.points)
        job.validate()
        return job

    def run(self):
        self.owner.flush_editor()
        try: job = self.job()
        except ValueError as exc: self.owner.error(exc); return
        self.owner.live_action('run',dict(self.owner.setup),job,callback=self.owner.accept_character)
