"""Cinematic weapon cloning and weapon-bearing attachments."""
from pathlib import Path
import re

from .backend import TagDocument
from .cinematic_script import script_from_text
from ..exceptions import ExportCancelled


CINEMATIC_BIPED = Path('objects/cinematics/cinematic_biped/cinematic_biped.biped')
TEMPLATES = Path(__file__).parent / 'templates' / 'cinematic_biped'


def player_weapon_clone_markers(actor):
    settings = actor.ob.nwo
    if not settings.cinematic_clone_player_weapon or Path(actor.original_tag).suffix.lower() != '.biped':
        return None
    markers = settings.cinematic_player_weapon_marker.strip(), settings.cinematic_player_weapon_child_marker.strip()
    if not markers[0]:
        raise ExportCancelled(f'{actor.name}: enter an actor marker for Clone Player Weapon')
    if any(char in marker for marker in markers for char in '"\
'):
        raise ExportCancelled(f'{actor.name}: weapon markers cannot contain quotes, backslashes or line breaks')
    if any(attachment.attachment_type.strip() and attachment.marker_name.strip().casefold() == markers[0].casefold()
           for attachment in settings.attachments):
        raise ExportCancelled(f'{actor.name}: use a free actor marker for Clone Player Weapon')
    return markers


def player_weapon_clone_script(target, markers):
    actor_marker, weapon_marker = markers
    return f'(cinematic_clone_players_weapon {target} "{actor_marker}" "{weapon_marker}")'


def cinematic_player_weapon_clone_script(name, markers, moved_markers=()):
    target = f'(cinematic_object_get "{name}")'
    empty = [f'(= (object_get_health (object_at_marker {target} "{marker}")) -1)'
             for marker in (markers[0], *moved_markers)]
    command = player_weapon_clone_script(target, markers)
    return f'(if (and (>= (object_get_health {target}) 0) {" ".join(empty)}) {command})'


def moved_weapon_markers(actor, start, moves):
    """Follow moves that can carry the clone away from its original marker."""
    occupied = {item.marker_name.strip().casefold() for item in actor.ob.nwo.attachments
                if item.attachment_type.strip()}
    seen = {start.casefold()}
    markers = []
    # A later cue can move the weapon back or build on an earlier move.
    for source, destination in moves:
        key = destination.casefold()
        if source.casefold() in seen and key not in seen and destination:
            seen.add(key)
            if key not in occupied and not any(char in destination for char in '"\\\r\n'):
                markers.append(destination)
    return markers


def read_cinematic_player_weapon_clone(script, corinth):
    if 'cinematic_clone_players_weapon' not in script:
        return None
    lisp = script_from_text(False, script)
    clone = re.search(
        r'\(cinematic_clone_players_weapon \(cinematic_object_get "([^"]+)"\) "([^"]+)" "([^"]*)"\)', lisp,
    )
    if clone is not None:
        name, *markers = clone.groups()
        target = re.escape(f'(cinematic_object_get "{name}")')
        tested = re.findall(rf'\(object_at_marker {target} "([^"]+)"\)', lisp)
        generated = cinematic_player_weapon_clone_script(name, markers, tested[1:])
        if script.strip() == script_from_text(corinth, generated).strip():
            return name, tuple(markers)
    return None


def cinematic_weapon_attachment(weapon, *, tags_root, game, definitions=None):
    """Reuse a biped with exactly the selected weapon in its primary slot."""
    if game not in {'halo3', 'halo3odst'}:
        return weapon
    weapon = Path(getattr(weapon, 'RelativePathWithExtension', weapon))
    if weapon.suffix.lower() != '.weapon':
        return weapon
    path = CINEMATIC_BIPED.with_name(f'cinematic_biped_{weapon.stem}.biped')
    with TagDocument(path, tags_root=tags_root, game=game, definitions=definitions) as biped:
        if biped.read_only:
            raise RuntimeError('Cannot create cinematic weapon attachments during a read-only operation')
        if biped.tag_is_new:
            template = biped.tags_root / CINEMATIC_BIPED
            if not template.is_file():
                template = TEMPLATES / CINEMATIC_BIPED.name
            biped._tag = biped.api.TagFile.read(template)

        unit = biped.required_field(biped.tag.root(), 'unit').as_struct()
        weapons = biped.block(unit, 'weapons')
        selected = biped.reference_from_path(weapon)
        if len(weapons) != 1 or biped.reference(weapons[0], 'weapon') != selected:
            weapons.clear()
            biped.set_reference(weapons[weapons.add()], 'weapon', selected)
            biped.tag_has_changes = True

        # The supplied template uses these shared model files. Keep project edits
        # and custom templates; install only missing dependencies of this model.
        obj = biped.required_field(unit, 'object').as_struct()
        model = biped.reference(obj, 'model')
        if model == biped.reference_from_path(CINEMATIC_BIPED.with_suffix('.model')):
            for extension in ('.model', '.render_model', '.model_animation_graph'):
                destination = biped.tags_root / CINEMATIC_BIPED.with_suffix(extension)
                if not destination.is_file():
                    source = TEMPLATES / destination.name
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    biped.api.TagFile.read(source).write_atomic(destination)
    return path
