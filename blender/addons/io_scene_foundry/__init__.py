import bpy
from . import startup
from . import foundry_output

from . import props
from . import tools
from . import ui
from . import export
from . import keymap
from . import icons
from . import preferences
from . import preference_store, object_type_defaults

modules = [
    preferences,
    props,
    ui,
    tools,
    export,
    keymap,
    icons,
]
            
def register():
    foundry_output.register()
    bpy.app.handlers.load_post.append(startup.load_handler)
    bpy.app.handlers.load_post.append(startup.load_set_output_state)
    bpy.app.handlers.save_post.append(startup.save_object_positions_to_tags)
    for module in modules:
        module.register()
    bpy.app.handlers.blend_import_post.append(startup.unlink_imported_instance_proxies)
    addon = bpy.context.preferences.addons.get(__package__)
    if addon is not None:
        preference_store.restore(addon.preferences)
    startup.load_projects()
    object_type_defaults.register()
    from .tags import detail_mip_lod
    detail_mip_lod.register()

def unregister():
    object_type_defaults.unregister()
    from .game import h1_tag_reload
    h1_tag_reload.stop_all()
    addon = bpy.context.preferences.addons.get(__package__)
    if addon is not None:
        preference_store.save(addon.preferences)
    from .tags import detail_mip_lod
    detail_mip_lod.unregister()
    bpy.app.handlers.blend_import_post.remove(startup.unlink_imported_instance_proxies)
    bpy.app.handlers.save_post.remove(startup.save_object_positions_to_tags)
    bpy.app.handlers.load_post.remove(startup.load_set_output_state)
    bpy.app.handlers.load_post.remove(startup.load_handler)
    for module in reversed(modules):
        module.unregister()
    foundry_output.unregister()
