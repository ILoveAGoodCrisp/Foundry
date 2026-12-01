"""Sample the mission dialogue draft after edits and Blender history changes."""
from .scenario import mission_dialogue


class Sampler:
    def __init__(self, controller):
        self.root = controller.root.resolve()
        self.path = (self.root/controller.source).resolve()
        self.original = None
        self.restore()

    def restore(self):
        self.dirty, self.sent, self.error = True, None, ''

    def tick(self, context):
        if not self.dirty:
            return None
        self.dirty = False
        edit = mission_dialogue.edit_for(context.scene, self.path, self.root, include_unchanged=True)
        if edit is not None and self.original is None:
            self.original = edit.before
        elif edit is None and self.original is not None:
            identity = mission_dialogue.save_history.key(context.scene, self.path)
            baseline = mission_dialogue._saved.get(identity, self.original)
            edit = mission_dialogue.tags.Edit(baseline, self.original)
        if edit is not None and edit != self.sent:
            self.sent = edit
            return edit
        return None
