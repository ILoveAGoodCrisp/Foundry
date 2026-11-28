"""Keep add-on settings when Blender removes its preferences on disable."""

import json
import os
from pathlib import Path
import tempfile


def settings_path():
    return Path(os.environ['APPDATA'], 'Foundry', 'preferences.json')


def _properties(preferences):
    # Projects have their own store; selection is rebuilt when projects load.
    excluded = {'rna_type', 'bl_idname', 'projects', 'current_project', 'current_project_index'}
    return (prop for prop in preferences.bl_rna.properties
            if prop.identifier not in excluded and not prop.is_readonly
            and prop.type in {'BOOLEAN', 'INT', 'FLOAT', 'STRING', 'ENUM'})


def save(preferences):
    temporary = None
    try:
        values = {}
        for prop in _properties(preferences):
            value = getattr(preferences, prop.identifier)
            if getattr(prop, 'is_array', False):
                value = list(value)
            elif isinstance(value, set):
                value = sorted(value)
            values[prop.identifier] = value
        path = settings_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8',
                                         dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            json.dump({'version': 1, 'preferences': values}, stream, indent=2)
            stream.write('\n')
        os.replace(temporary, path)
        return True
    except (OSError, ValueError, TypeError, AttributeError) as error:
        print(f'Foundry: could not back up preferences: {error}')
        return False
    finally:
        if temporary is not None and temporary.exists():
            try:
                temporary.unlink()
            except OSError:
                pass


def reset(preferences):
    """Unset RNA values to use declared defaults, including dynamic enums."""
    for prop in _properties(preferences):
        preferences.property_unset(prop.identifier)
    return save(preferences)


def restore(preferences):
    try:
        data = json.loads(settings_path().read_text(encoding='utf-8'))
        if not isinstance(data, dict) or data.get('version') != 1:
            return
        values = data.get('preferences')
        if not isinstance(values, dict):
            return
    except FileNotFoundError:
        return
    except (OSError, ValueError) as error:
        print(f'Foundry: could not restore preferences: {error}')
        return
    for prop in _properties(preferences):
        name = prop.identifier
        # Object type defaults are saved here immediately by their panel buttons.
        if name not in values or (name != 'object_type_defaults' and preferences.is_property_set(name)):
            continue
        try:
            value = values[name]
            if prop.type == 'ENUM' and prop.is_enum_flag:
                value = set(value)
            setattr(preferences, name, value)
        except (TypeError, ValueError, AttributeError) as error:
            print(f'Foundry: could not restore preference {name}: {error}')
