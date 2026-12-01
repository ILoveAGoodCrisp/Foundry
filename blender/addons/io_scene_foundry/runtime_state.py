"""Transient operation state; never stored in a blend's property groups."""

_scenes = {}


def clear():
    _scenes.clear()


def scene_boolean(name):
    def get(owner):
        return _scenes.get(owner.id_data.session_uid, {}).get(name, False)

    def set(owner, value):
        _scenes.setdefault(owner.id_data.session_uid, {})[name] = bool(value)

    return dict(get=get, set=set, options={'SKIP_SAVE'})
