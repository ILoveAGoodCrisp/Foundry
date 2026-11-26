"""Per-game saved player profile picker and customization editor."""
from functools import lru_cache
import textwrap
import zlib
import bpy

from .. import utils
from ..game import tagtest_profiles as profiles
from ..game import player_profile_catalog as game_profiles

_profile_items = []
_choice_items = {}


def _game(self=None):
    frozen = getattr(self, 'profile_game', '') if self is not None else ''
    try:
        value = frozen or utils.get_game()
    except (AttributeError, RuntimeError):
        # RNA may ask for enum items while the add-on is registering, before
        # the scene's Foundry properties and project are available.
        value = 'reach'
    return value if value in profiles.GAMES else 'reach'


def body_items(self, context):
    return game_profiles.bodies(_game(self))


def _areas(self):
    if _game(self)=='reach':return [(key,label) for key,label,_ in profiles.AREAS]
    return [(key,label) for key,label in _catalog(self).specs if key not in dict(profiles.PERSONAL_AREAS)]


@lru_cache(maxsize=64)
def _library_items(values):
    return [('NONE', 'Game Default', 'Use the game\'s original player settings', 0)] + [
        (identifier, name, gamertag, i + 1) for i, (identifier, name, gamertag) in enumerate(values)]


def profile_items(self, context):
    global _profile_items
    try:
        library = profiles.load()
        _profile_items = _library_items(tuple((p.id, p.name, p.gamertag) for p in library.for_game(_game())))
    except (OSError, ValueError):
        _profile_items = [('NONE', 'Game Default', 'Saved profiles could not be read', 0)]
    return _profile_items


def selected_get(self):
    try:
        library = profiles.load()
        selected = library.selected(_game())
        return next((i + 1 for i, p in enumerate(library.for_game(_game())) if p == selected), 0)
    except (OSError, ValueError):
        return 0


def selected_set(self, value):
    try:
        library = profiles.load()
        game = _game()
        values = library.for_game(game)
        if not 0 <= value <= len(values):
            return
        library.select(game, values[value - 1].id if value else '')
        profiles.save(library)
        _choice_items.pop('error', None)
    except (OSError, ValueError) as error:
        # RNA setters cannot return an operator report. The picker displays the
        # last saved selection, and the panel exposes the read/write failure.
        print(f'Foundry: could not select player profile: {error}')
        _choice_items['error'] = str(error)


def _catalog(self=None):
    root = getattr(self, 'profile_tags_root', '') if self is not None else ''
    game = _game(self)
    root = root or utils.get_tags_path()
    return profiles.catalog(root) if game=='reach' else game_profiles.catalog(root,game)


def _saved(self):
    identifier = getattr(self, 'source_profile_id', '') or self.profile_id
    return next((p for p in profiles.load().for_game(_game(self)) if p.id == identifier), None)


def _duplicate_name(name, library, game):
    names = {p.name.casefold() for p in library.for_game(game)}
    number = 1
    while True:
        suffix = ' (Copy)' if number == 1 else f' (Copy {number})'
        base = name
        while len((base + suffix).encode('utf-16le')) // 2 > 80:
            base = base[:-1]
        candidate = base + suffix
        if candidate.casefold() not in names:
            return candidate
        number += 1


@lru_cache(maxsize=128)
def _armor_items(choices, old):
    # Keep callback strings alive and identifiers stable if a tag's entries
    # are reordered while the customization dialog is open.
    result = [(profiles.DEFAULT, 'Game Default', 'Keep the game\'s choice', 0)]
    for choice in choices:
        number = (zlib.crc32(choice.id.encode('utf-8')) & 0x7fffffff) or 1
        result.append((choice.id, choice.label, f'Use {choice.label}', number))
    if old != profiles.DEFAULT and not any(c[0] == old for c in result):
        number = (zlib.crc32(old.encode('utf-8')) & 0x7fffffff) or 1
        result.append((old, f'Missing: {old}', 'Choose an available replacement before launching', number))
    return result


@lru_cache(maxsize=64)
def _color_items(colors, missing):
    return [(profiles.DEFAULT, 'Game Default', 'Keep the game\'s color', 0)] + [
        (str(i), label, label, i + 1) for i, label in enumerate(colors)] + [
        (str(i), f'Missing Color {i + 1}', 'Choose an available replacement', i + 1) for i in missing]


def armor_items(key):
    def items(self, context):
        choices = [(profiles.DEFAULT, 'Game Default', 'Keep the game\'s choice', 0)]
        try:
            catalog = _catalog(self)
            saved = _saved(self)
            old = (getattr(saved, key) if key in dict(profiles.PERSONAL_AREAS) else
                   saved.armor.get(key, profiles.DEFAULT)) if saved else profiles.DEFAULT
            choices = _armor_items(catalog.areas.get(key, ()), old)
        except (OSError, ValueError, RuntimeError) as error:
            _choice_items['error'] = str(error)
        _choice_items[key] = choices
        return choices
    return items


def color_items(self, context):
    choices = [('GAME_DEFAULT', 'Game Default', 'Keep TagTest\'s color', 0)]
    try:
        catalog = _catalog(self)
        saved = _saved(self)
        missing = set()
        if saved:
            missing = {getattr(saved, name) for name in game_profiles.color_fields(_game(self))
                       if getattr(saved, name) >= len(catalog.colors)}
        choices = _color_items(catalog.colors, tuple(sorted(missing)))
    except (OSError, ValueError, RuntimeError):
        pass
    _choice_items['colors'] = choices
    return choices


class NWO_OT_TagTestProfile(bpy.types.Operator):
    """Save a player name, armor and colors for this game's launches"""
    bl_idname = 'nwo.tagtest_profile_edit'
    bl_label = 'Player Profile'

    edit: bpy.props.BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})
    duplicate: bpy.props.BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})
    profile_id: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    source_profile_id: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    profile_game: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    profile_tags_root: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    profile_name: bpy.props.StringProperty(name='Profile Name', default='New Profile', maxlen=81)
    gamertag: bpy.props.StringProperty(name='Gamertag', default='Player', maxlen=16,
        description='Player name used by TagTest and TagPlay; up to 15 letters, numbers, spaces, or parentheses')
    appearance_source: bpy.props.EnumProperty(name='Appearance on Launch', default='SAVED', items=(
        ('SAVED', 'Saved Profile', 'Apply this saved armor and colors without reading MCC'),
        ('PREFERENCE', 'Use Launch Preferences', 'Follow the MCC appearance preference; keep this saved gamertag and Reach credits')))
    load_mcc: bpy.props.BoolProperty(name='Load from MCC', options={'SKIP_SAVE'},
        description='Copy this game\'s MCC appearance into the profile, then customise and save it')
    mcc_error: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    mcc_warnings: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    use_credits: bpy.props.BoolProperty(name='Custom Credits',
        description='Use a saved credit amount in Reach profile readouts on each launch; leave off for Game Default')
    credits: bpy.props.IntProperty(name='Credits', default=0, min=0, max=profiles.MAX_CREDITS,
        description='Credit amount applied on launch; earnings and purchases are not saved back to this profile')
    body: bpy.props.EnumProperty(name='Character', items=body_items)
    primary_color: bpy.props.EnumProperty(name='Primary Color', items=color_items)
    secondary_color: bpy.props.EnumProperty(name='Secondary Color', items=color_items)
    tertiary_color: bpy.props.EnumProperty(name='Tertiary Color', items=color_items)
    for key, label, _ in profiles.AREAS:
        __annotations__[key] = bpy.props.EnumProperty(name=label, items=armor_items(key))
    for key, label in profiles.PERSONAL_AREAS:
        __annotations__[key] = bpy.props.EnumProperty(name=label, items=armor_items(key),
            description=('Spartan visor color applied on launch' if key=='visor' else
                         'Spartan voice used in Firefight; Noble Six follows the selected character gender'))
    for key in profiles.EXTRA_AREAS:
        __annotations__[key] = bpy.props.EnumProperty(name=game_profiles.AREA_LABELS.get(key,key.title()),items=armor_items(key))

    def invoke(self, context, event):
        try:
            self.profile_game = _game()
            self.profile_tags_root = str(utils.get_tags_path())
            _catalog(self)
            library = profiles.load()
            duplicate = getattr(self, 'duplicate', False)
            saved = library.selected(self.profile_game) if self.edit or duplicate else None
            if (self.edit or duplicate) and saved is None:
                raise ValueError('Select a saved profile to duplicate' if duplicate else 'Select a saved profile to edit')
            self.source_profile_id = saved.id if duplicate else ''
            self.profile_id = saved.id if saved and not duplicate else profiles.new_id()
            self.profile_name = (_duplicate_name(saved.name, library, self.profile_game) if duplicate else
                                 saved.name if saved else 'New Profile')
            self.appearance_source = saved.appearance_source if saved else 'SAVED'
            if duplicate:
                self.load_mcc = False
            if self.load_mcc and saved is None:
                names = {p.name.casefold() for p in profiles.load().for_game(self.profile_game)}
                base_name = f'MCC {game_profiles.LABELS[self.profile_game]}'
                self.profile_name = base_name
                number = 2
                while self.profile_name.casefold() in names:
                    self.profile_name = f'{base_name} ({number})'
                    number += 1
            self.gamertag = saved.gamertag if saved else 'Player'
            self.use_credits = saved is not None and saved.credits >= 0
            self.credits = max(0, saved.credits) if saved else 0
            self.body = saved.body if saved else profiles.DEFAULT
            for key in [key for key,_,_ in profiles.AREAS]+list(profiles.EXTRA_AREAS):
                setattr(self, key, saved.armor.get(key, profiles.DEFAULT) if saved else profiles.DEFAULT)
            for key, _ in profiles.PERSONAL_AREAS:
                setattr(self, key, getattr(saved, key) if saved else profiles.DEFAULT)
            for name in (*profiles.ARMOR_COLORS,'tertiary_color'):
                value = getattr(saved, name) if saved else -1
                setattr(self, name, str(value) if value >= 0 else profiles.DEFAULT)
            self._mcc_state = None
            self.check(context)
        except (OSError, ValueError, RuntimeError) as error:
            self.report({'ERROR'}, str(error))
            return {'CANCELLED'}
        return context.window_manager.invoke_props_dialog(self, width=470, confirm_text='Save Profile')

    def check(self, context):
        game = _game(self)
        tags_root = getattr(self, 'profile_tags_root', '') or utils.get_tags_path()
        state = self.load_mcc, game, str(tags_root)
        if state == getattr(self, '_mcc_state', None):
            return False
        self._mcc_state = state
        self.mcc_error = self.mcc_warnings = ''
        if not self.load_mcc:
            return True
        try:
            from ..game.tagtest_profile_mcc import read
            _, imported = read(tags_root, game=game)
            # Apply only after the whole source has been resolved. Identity,
            # credits and the profile ID/name remain the user's draft values.
            self.body = imported.body
            for key in [key for key, _, _ in profiles.AREAS] + list(profiles.EXTRA_AREAS):
                setattr(self, key, imported.armor.get(key, profiles.DEFAULT))
            for key, _ in profiles.PERSONAL_AREAS:
                setattr(self, key, getattr(imported, key))
            colors = dict(zip(game_profiles.color_fields(game), imported.colors))
            for name in (*profiles.ARMOR_COLORS, 'tertiary_color'):
                value = colors.get(name, -1)
                setattr(self, name, str(value) if value >= 0 else profiles.DEFAULT)
            self.appearance_source = 'SAVED'
            self.mcc_warnings = '\n'.join(imported.warnings)
        except (OSError, ValueError, RuntimeError) as error:
            self.mcc_error = str(error)
        return True

    def execute(self, context):
        try:
            self.check(context)
            if self.load_mcc and self.mcc_error:
                raise ValueError(self.mcc_error)
            def color(name):
                value = getattr(self, name)
                return -1 if value == profiles.DEFAULT else int(value)
            profile = profiles.Profile(self.profile_id or profiles.new_id(), self.profile_name.strip(),
                self.gamertag.strip(), {key: getattr(self, key) for key, _ in _areas(self)
                                      if getattr(self, key) != profiles.DEFAULT}, self.body,
                primary_color=color('primary_color'), secondary_color=color('secondary_color'),
                credits=self.credits if self.use_credits and _game(self)=='reach' else -1,
                visor=self.visor, firefight_voice=self.firefight_voice if _game(self)=='reach' else profiles.DEFAULT,
                game=_game(self), tertiary_color=color('tertiary_color') if _game(self)=='halo3' else -1,
                appearance_source=self.appearance_source)
            _catalog(self).resolve(profile)
            profiles.put(profile)
            _choice_items.pop('error', None)
        except (OSError, ValueError, RuntimeError) as error:
            self.report({'ERROR'}, str(error))
            return {'CANCELLED'}
        self.report({'INFO'}, f'Saved {profile.name}; applies on the next {game_profiles.LABELS[profile.game]} game launch')
        return {'FINISHED'}

    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        layout.use_property_decorate = False
        game = _game(self)
        layout.prop(self, 'appearance_source')
        if self.appearance_source=='PREFERENCE' and utils.get_prefs().mcc_profile_on_launch:
            layout.label(text='Current MCC appearance replaces saved armour.', icon='INFO')
        source = layout.box()
        source.use_property_split = False
        source.prop(self, 'load_mcc')
        if self.load_mcc:
            source.label(text='Name and credits stay as chosen below.' if game=='reach' else 'Your chosen name is kept.')
            source.label(text='Copies the most recently saved MCC appearance.')
            messages = [self.mcc_error] if self.mcc_error else self.mcc_warnings.splitlines()
            for message in messages[:3]:
                for line in textwrap.wrap(message, width=58):
                    source.label(text=line, icon='ERROR' if self.mcc_error else 'INFO')
            if len(messages) > 3:
                source.label(text=f'{len(messages)-3} more unavailable choices use Game Default.', icon='INFO')
        layout.prop(self, 'profile_name')
        layout.prop(self, 'gamertag')
        if game=='reach':layout.prop(self, 'use_credits')
        if game=='reach' and self.use_credits:
            layout.prop(self, 'credits')
            layout.label(text='Launch preset; does not enable Armory progression.', icon='INFO')
        if len(game_profiles.bodies(game))>1:layout.prop(self, 'body')
        layout.separator()
        for name in game_profiles.color_fields(game):
            layout.prop(self, name)
        if game!='reach':
            catalog=_catalog(self)
            for key,label in catalog.specs:
                if key=='visor':
                    if self.body!='ELITE':layout.prop(self,key)
                    continue
                group=catalog.groups.get(key,'all')
                if group!='all' and (group=='elite')!=(self.body=='ELITE'):continue
                layout.prop(self,key)
            layout.label(text='Saved for future launches, including Live View.')
            return
        spartan = layout.column()
        spartan.enabled = self.body != 'ELITE'
        spartan.prop(self, 'visor')
        spartan.prop(self, 'firefight_voice')
        layout.separator()
        if self.body != 'ELITE':
            for key, _, _ in profiles.MODEL_AREAS[:-1]:
                layout.prop(self, key)
            layout.prop(self, 'spartan_effect')
        if self.body in {'ELITE', profiles.DEFAULT}:
            layout.prop(self, 'elite')
            layout.prop(self, 'elite_effect')
        layout.separator()
        layout.label(text='Saved for future launches, including Live View.')


class NWO_OT_TagTestProfileDelete(bpy.types.Operator):
    """Remove the selected saved player profile for this game"""
    bl_idname = 'nwo.tagtest_profile_delete'
    bl_label = 'Delete Player Profile'

    def execute(self, context):
        try:
            library = profiles.load()
            game = _game()
            selected = library.selected(game)
            if selected is None:
                raise ValueError('Select a saved profile to delete')
            library.profiles.remove(selected)
            library.select(game,'')
            profiles.save(library)
        except (OSError, ValueError) as error:
            self.report({'ERROR'}, str(error))
            return {'CANCELLED'}
        self.report({'INFO'}, f'Deleted {selected.name}')
        return {'FINISHED'}


def draw(layout, settings):
    box = layout.box()
    game = _game()
    box.label(text='Player Profile')
    try:
        library = profiles.load()
        selected = library.selected(game)
        if selected and selected.appearance_source=='SAVED':
            box.label(text='Using saved appearance', icon='INFO')
        elif utils.get_prefs().mcc_profile_on_launch:
            box.label(text='Using current MCC appearance on launch', icon='INFO')
        row = box.row(align=True)
        row.prop(settings, 'tagtest_profile', text='')
        operator = row.operator('nwo.tagtest_profile_edit', text='', icon='ADD')
        operator.edit = operator.duplicate = operator.load_mcc = False
        row = box.row(align=True)
        row.enabled = selected is not None
        operator = row.operator('nwo.tagtest_profile_edit', text='Edit Profile', icon='GREASEPENCIL')
        operator.edit, operator.load_mcc = True, False
        operator.duplicate = False
        row.operator('nwo.tagtest_profile_delete', text='', icon='X')
        row = box.row()
        row.enabled = selected is not None
        operator = row.operator('nwo.tagtest_profile_edit', text='Duplicate Profile', icon='DUPLICATE')
        operator.duplicate = True
        operator.edit = operator.load_mcc = False
        operator = box.operator('nwo.tagtest_profile_edit', text='Load from MCC', icon='IMPORT')
        operator.edit = selected is not None
        operator.duplicate = False
        operator.load_mcc = True
        if selected is not None:
            box.label(text=f'Gamertag: {selected.gamertag}')
            if selected.credits >= 0:
                box.label(text=f'Credits: {selected.credits:,}')
        if _choice_items.get('error'):
            box.label(text=_choice_items['error'], icon='ERROR')
    except (OSError, ValueError) as error:
        box.label(text=str(error), icon='ERROR')


classes = (NWO_OT_TagTestProfile, NWO_OT_TagTestProfileDelete)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)


def unregister():
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
    _choice_items.clear()
    _library_items.cache_clear()
    _armor_items.cache_clear()
    _color_items.cache_clear()
