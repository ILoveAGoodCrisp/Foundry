"""Publish AI templates after the normal exporter has written the asset unit."""
from dataclasses import dataclass
from pathlib import Path

from .. import utils
from .ai import AI_TAG_FAMILIES, AI_UNIT_FAMILIES
from .backend import TagDocument, read_only_tags
from .template_metadata import MetadataTransfer


@dataclass(frozen=True)
class AISource:
    game: str
    root: Path
    path: Path

    def open(self):
        with read_only_tags():
            return TagDocument(self.path, tags_root=self.root, game=self.game, must_exist=True)


LINKS = {
    "actor_variant": ("actor definition", "major variant"),
    "character": ("parent character", "style", "major character"),
}


def asset_tag(asset, kind):
    return asset.parent / f"{asset.name}.{kind}"


class AIOutputs:
    def __init__(self, project, redirects, port_reference=None):
        self.game = project.game
        self.root = Path(project.tags_directory).resolve()
        self.redirects = redirects
        self.port_reference = port_reference
        self.visiting = set()
        self.outputs = set()

    def link_dependencies(self, original, source, *, style=None):
        for name in LINKS.get(source.path.suffix[1:], ()):
            if name == "style" and style is not None:
                continue
            reference = original.reference(original.tag.root(), name, skip_unsupported=True)
            if reference is None or reference.Extension not in AI_TAG_FAMILIES:
                continue
            path = Path(reference.RelativePathWithExtension)
            relative = self.redirects.get(source.root, {}).get(path, path)
            if not relative.is_absolute() and not relative.drive and ".." not in relative.parts:
                full = (self.root / relative).resolve()
                # Explicit output bindings are written with the asset's unit.
                if full.is_relative_to(self.root) and (relative == path or full.is_file()):
                    if full.is_file():
                        self.outputs.add(full)
                    elif reference.IsTagFileAccessible():
                        self.publish(full, [AISource(source.game, source.root, path)])

    def publish(self, destination, sources, *, unit=None, actor=None, style=None):
        from blam_tags import BlamTagsError
        destination = destination.resolve()
        if not destination.is_relative_to(self.root) or destination in self.visiting:
            return
        existing = destination.is_file()
        if existing and unit is None:
            self.outputs.add(destination)
            return
        if any((source.root / source.path).resolve() == destination for source in sources):
            self.outputs.add(destination)
            return
        kind = destination.suffix[1:]
        self.visiting.add(destination)
        try:
            with TagDocument(destination, tags_root=self.root, game=self.game) as target:
                if target.tag_is_new:
                    for source in sources:
                        with source.open() as original:
                            if source.path.suffix == destination.suffix:
                                self.link_dependencies(original, source, style=style)
                            copier = MetadataTransfer(original, target, self.redirects.get(source.root),
                                                      port_reference=self.port_reference)
                            copier.apply(kind)
                            if unit is None and target.tag.root().field("unit"):
                                field = original.tag.root().field("unit")
                                reference = copier.reference(field.value) if field else None
                                if reference:
                                    target.tag.root().field("unit").set(reference)
                    if actor is not None and actor.is_file():
                        target.set_reference(target.tag.root(), "actor definition", actor)
                    if style is not None and style.is_file():
                        target.set_reference(target.tag.root(), "style", style)
                if unit is not None:
                    target.set_reference(target.tag.root(), "unit", unit)
            self.outputs.add(destination)
            if not existing:
                print(f"- {destination.name}: imported AI template metadata")
        except (BlamTagsError, OSError, RuntimeError, ValueError, TypeError) as error:
            utils.print_warning(f"Could not prepare AI tag {destination.name}: {error}")
        finally:
            self.visiting.remove(destination)


def export_ai_templates(scene, project, asset, redirects, *, port_reference=None):
    from .imported_templates import bound_origin, source_root
    selected = {}
    unit_sources = set()
    for kind in AI_TAG_FAMILIES:
        key = "template_" + kind
        value = getattr(scene, key, "").strip()
        if not value:
            continue
        origin = bound_origin(scene, key)
        root = (source_root(origin) if origin else Path(project.tags_directory)).resolve()
        path = (root / (origin["path"] if origin else value)).resolve()
        if path.suffix.casefold() != "." + kind or not path.is_relative_to(root):
            utils.print_warning(f"Invalid {kind} template path: {value}")
            continue
        selected[kind] = AISource(origin["game"] if origin else project.game, root, path.relative_to(root))
        if kind != "style" and origin and origin.get("unit"):
            unit_sources.add((root, Path(origin["unit"])))
    if not selected:
        return set()

    outputs = AIOutputs(project, redirects, port_reference)
    style_output = None
    if project.game != "halo1" and "style" in selected:
        style = selected["style"]
        destination = asset_tag(asset, "style")
        redirects.setdefault(style.root, {})[style.path] = destination.relative_to(outputs.root)
        outputs.publish(destination, [style])
        if destination.is_file():
            style_output = destination
    unit_kinds = {path.suffix[1:] for _, path in unit_sources} & AI_UNIT_FAMILIES
    unit_candidates = {asset_tag(asset, kind) for kind in unit_kinds if asset_tag(asset, kind).is_file()}
    if not unit_candidates:
        unit_candidates = {asset_tag(asset, kind) for kind in AI_UNIT_FAMILIES
                           if getattr(scene, "output_" + kind, False) and asset_tag(asset, kind).is_file()}
    if not selected.keys() & {"character", "actor", "actor_variant"}:
        return outputs.outputs
    if len(unit_candidates) != 1:
        utils.print_warning("AI output needs one exported biped, vehicle, creature or giant")
        return outputs.outputs
    unit = unit_candidates.pop()
    for root, path in unit_sources:
        redirects.setdefault(root, {})[path] = unit.relative_to(outputs.root)

    if project.game == "halo1":
        actor = asset_tag(asset, "actor")
        character = selected.get("character")
        actor_source = selected.get("actor") or character
        variant_source = selected.get("actor_variant") or character
        if actor_source is not None:
            outputs.publish(actor, [actor_source])
        if variant_source is not None:
            outputs.publish(asset_tag(asset, "actor_variant"), [variant_source], unit=unit, actor=actor)
    else:
        character = selected.get("character")
        sources = [character] if character else [selected[kind] for kind in ("actor", "actor_variant") if kind in selected]
        destination = asset_tag(asset, "character")
        if character:
            redirects.setdefault(character.root, {})[character.path] = destination.relative_to(outputs.root)
        outputs.publish(destination, sources, unit=unit, style=style_output)
    return outputs.outputs
