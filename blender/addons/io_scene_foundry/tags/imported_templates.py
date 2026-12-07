"""Resolve imported templates against their recorded project for the duration of export."""
from contextlib import contextmanager
from pathlib import Path

from .. import utils
from .ai import AI_TAG_FAMILIES
from .backend import TagDocument, read_only_tags
from .template_metadata import MetadataTransfer, OBJECTS, SETTINGS

CLASSIC = {"gbxmodel": "render_model", "model_collision_geometry": "collision_model",
           "model_animations": "model_animation_graph", "physics": "physics_model"}
CLASSIC_OUTPUT = {current: old for old, current in CLASSIC.items()}


def remember_component(scene, kind, files):
    """Keep standalone imports available after a project switch without enabling native copying."""
    key = "template_" + kind
    if len(files) != 1 or getattr(scene, key, ""):
        return
    project = utils.get_project()
    relative = utils.relative_path(files[0])
    remember_templates(scene, project, project.tags_directory, {kind: relative}, standalone=True)


def remember_templates(scene, project, root, paths, *, standalone=False):
    records = scene.get("template_origins")
    if records is None:
        scene["template_origins"] = {}
        records = scene["template_origins"]
    for extension, path in paths.items():
        kind = extension.lstrip(".")
        if project.game == "halo1" and kind == "model":
            kind = "render_model"
        key = "template_" + CLASSIC.get(kind, kind)
        if not path or (not standalone and hasattr(scene, key) and Path(getattr(scene, key)) != Path(path)):
            continue
        records[key] = dict(path=str(path), binding="" if standalone else str(path),
                            game=project.game, root=str(root),
                            project_id=getattr(project, "project_id", ""))


def remember_ai_templates(scene, project, source_file, resolved):
    """Retain the selected AI tag as well as the unit the importer opened."""
    root = resolved.unit.root
    source = Path(source_file).resolve().relative_to(root)
    paths = {source.suffix[1:]: str(source)}
    with read_only_tags():
        if resolved.actor_variant is not None:
            paths["actor_variant"] = resolved.actor_variant.RelativePathWithExtension
            with TagDocument(paths["actor_variant"], tags_root=root, game=project.game, must_exist=True) as variant:
                actor = variant.reference(variant.tag.root(), "actor definition", skip_unsupported=True)
                if actor and actor.IsTagFileAccessible():
                    paths["actor"] = actor.RelativePathWithExtension
        elif source.suffix == ".character":
            with TagDocument(source, tags_root=root, game=project.game, must_exist=True) as character:
                style = character.reference(character.tag.root(), "style", skip_unsupported=True)
                if style and style.IsTagFileAccessible():
                    paths["style"] = style.RelativePathWithExtension
    for kind in AI_TAG_FAMILIES:
        key = "template_" + kind
        scene[key] = paths.get(kind, "")
        records = scene.get("template_origins")
        if records is not None and key in records:
            del records[key]
    remember_templates(scene, project, root, paths)
    for kind in paths:
        scene["template_origins"]["template_" + kind]["unit"] = resolved.unit.RelativePathWithExtension


def source_root(origin):
    if origin["project_id"]:
        for candidate in utils.get_prefs().projects:
            if candidate.project_id == origin["project_id"] and candidate.game == origin["game"]:
                return Path(candidate.tags_directory)
    return Path(origin["root"])


def bound_origin(owner, key):
    origin = owner.get("template_origins", {}).get(key)
    if origin is None:
        return None
    if Path(getattr(owner, key, origin["path"])) != Path(origin.get("binding", origin["path"])):
        return None
    return origin


def foreign_origin(owner, key, game):
    origin = bound_origin(owner, key)
    return origin if origin is not None and origin["game"] != game else None


def native_node_order_source(scene, armature, game):
    """Use a node order override only when it was authored for the destination."""
    if armature is None:
        return ""
    path = armature.nwo.node_order_source.strip()
    origin = scene.get("template_origins", {}).get("template_render_model")
    if path and origin and origin["game"] != game and Path(path) == Path(origin["path"]):
        return ""
    return path


def initialize_document(owner, target, kind):
    if not target.tag_is_new:
        return
    origin = foreign_origin(owner, "template_" + kind, target.game)
    if not origin:
        return
    try:
        with read_only_tags():
            original = TagDocument(origin["path"], tags_root=source_root(origin),
                                   game=origin["game"], must_exist=True, allow_linked_read=True)
    except Exception as error:
        utils.print_warning(f"Could not read {kind} metadata: {error}")
        return
    with original as source:
        copier = MetadataTransfer(source, target)
        copier.apply(kind)
        report(copier, target.system_path, origin)


def report(copier, destination, origin):
    if copier.count:
        print(f"- {destination.name}: imported template metadata from {origin['game']}")


def upgrade(destination, project, origin, redirects, *, defer_model_attachments=False,
            port_reference=None):
    root = source_root(origin)
    with read_only_tags():
        original = TagDocument(origin["path"], tags_root=root, game=origin["game"], must_exist=True,
                               allow_linked_read=True)
    with original as source, TagDocument(destination, tags_root=project.tags_directory,
                                         game=project.game, must_exist=True) as target:
        # Only called for paths absent before this export. Tool may leave the
        # active material table empty even when it compiled collision materials.
        copier = MetadataTransfer(source, target, redirects, initialize_model_materials=True,
                                  defer_model_attachments=defer_model_attachments,
                                  port_reference=port_reference)
        kind = destination.suffix[1:]
        if project.game == "halo1" and kind == "model":
            kind = "render_model"
        copier.apply(CLASSIC.get(kind, kind))
    report(copier, destination, origin)


@contextmanager
def imported_templates(scene, project, asset_path, asset_name, export_settings=None, *, single_animation=False,
                       redirects=None, defer_model_attachments=False, effect_dependencies=None,
                       report_sounds=True):
    saved = {}
    pending = []
    redirects = {} if redirects is None else redirects
    try:
        for key in list(scene.get("template_origins", {})):
            if key.removeprefix("template_") in AI_TAG_FAMILIES:
                continue
            origin = foreign_origin(scene, key, project.game) if project else None
            if origin is None:
                continue
            path = Path(origin["path"])
            if getattr(scene, key, ""):
                # Bypass path update callbacks while native template readers run.
                saved[key] = getattr(scene, key)
                scene[key] = ""
            kind = key.removeprefix("template_")
            if kind not in OBJECTS and kind not in SETTINGS:
                continue
            if project.game == "halo1" and kind == "model":
                # CE stores author damage metadata in the collision tag.
                kind = "collision_model"
            if project.game == "halo1":
                if kind == "render_model":
                    kind = getattr(export_settings, "halo1_model_type", "gbxmodel")
                else:
                    kind = CLASSIC_OUTPUT.get(kind, kind)
            relative = Path(utils.relative_path(asset_path), asset_name + "." + kind)
            destination = Path(project.tags_directory, relative)
            redirects.setdefault(source_root(origin), {})[path] = relative
            if not destination.exists():
                pending.append((destination, origin))
            else:
                print(f"- {destination.name}: retained existing destination metadata "
                      "(imported templates initialize new tags only)")
            if origin["game"] == "halo1" and path.suffix == ".model_collision_geometry" and project.game != "halo1":
                model = destination.with_suffix(".model")
                if not model.exists():
                    pending.append((model, origin))
        yield
        writes_tags = project and getattr(export_settings, "export_mode", "FULL") in {"FULL", "TAGS"}
        port_reference = effect_dependencies.resolve if effect_dependencies else None
        ai_tags = set()
        if writes_tags:
            asset = Path(project.tags_directory, utils.relative_path(asset_path), asset_name).resolve()
            if not single_animation and getattr(scene, "asset_type", "model") == "model":
                from .ai_export import export_ai_templates
                ai_tags = export_ai_templates(scene, project, asset, redirects, port_reference=port_reference)
        # Model variants must exist before resolving an object’s default variant.
        for destination, origin in sorted(pending if writes_tags else (), key=lambda item: item[0].suffix != ".model"):
            if destination.is_file():
                try:
                    upgrade(destination, project, origin, redirects[source_root(origin)],
                            defer_model_attachments=defer_model_attachments,
                            port_reference=port_reference)
                except Exception as error:
                    utils.print_warning(f"Could not transfer metadata from {origin['path']}: {error}")
        if writes_tags:
            from .export_sound_report import asset_tags, report_missing_sounds
            if effect_dependencies:
                effect_dependencies.outputs.update(ai_tags)
                if report_sounds:
                    ai_tags.update(effect_dependencies.outputs)
                    effect_dependencies.report()
                else:
                    effect_dependencies.outputs.update(asset_tags(project, asset))
            if report_sounds:
                report_missing_sounds(project, asset, ai_tags)
    finally:
        for key, path in saved.items():
            scene[key] = path
