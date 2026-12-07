"""Export model-variant children through their own normal asset export."""
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from subprocess import CalledProcessError

import bpy

from .. import utils
from ..exceptions import ExportCancelled
from ..project import ExternalProject
from ..tags.backend import TagDocument, read_only_tags
from ..tags.imported_templates import bound_origin, imported_templates, source_root
from ..tags.object import ObjectDocument
from ..tags.template_metadata import OBJECTS


@dataclass(frozen=True)
class Attachment:
    variant: str
    parent_marker: str
    child_marker: str
    child_variant: str
    source: Path


def value(row, name):
    field = row.field(name)
    return field.value if field is not None else ""


def variants(document):
    field = document.tag.root().field("variants")
    return field.as_block() if field is not None else ()


def attachments_from(document):
    for variant in variants(document):
        field = variant.field("objects")
        for row in field.as_block() if field is not None else ():
            ref = document.reference(row, "child object", skip_unsupported=True)
            if ref and ref.Extension in OBJECTS:
                yield Attachment(value(variant, "name"), value(row, "parent marker"), value(row, "child marker"),
                                 value(row, "child variant name"), Path(ref.RelativePathWithExtension))


@contextmanager
def temporary_scene(context, parent, name="Foundry attachment export"):
    window = context.window
    original = window.scene
    mains = [scene for scene in bpy.data.scenes if scene.nwo.is_main_scene]
    objects = set(bpy.data.objects)
    collections = set(bpy.data.collections)
    datablocks = [(items, set(items)) for items in (
        bpy.data.meshes, bpy.data.armatures, bpy.data.actions, bpy.data.materials)]
    scratch = bpy.data.scenes.new(name)
    try:
        for scene in mains:
            scene.nwo.is_main_scene = False
        scratch.nwo.is_main_scene = True
        scratch.nwo.scene_project = parent.scene_project
        scratch.nwo.scene_project_id = parent.scene_project_id
        scratch.nwo.scene_project_snapshot = parent.scene_project_snapshot
        scratch.nwo.asset_type = "model"
        scratch.nwo.scale = parent.scale
        scratch.nwo.forward_direction = parent.forward_direction
        window.scene = scratch
        from ..startup import initialize_scene_defaults
        initialize_scene_defaults(scratch)
        yield scratch
    finally:
        imported_objects = set(scratch.objects) - objects
        imported_collections = set(scratch.collection.children_recursive) - collections
        window.scene = original
        bpy.data.scenes.remove(scratch)
        for scene in mains:
            scene.nwo.is_main_scene = True
        for obj in imported_objects:
            if not obj.users_scene:
                bpy.data.objects.remove(obj, do_unlink=True)
        remaining = {collection for scene in bpy.data.scenes for collection in scene.collection.children_recursive}
        for collection in imported_collections - remaining:
            bpy.data.collections.remove(collection)
        for items, before in datablocks:
            for item in set(items) - before:
                if item.users == int(item.use_fake_user):
                    items.remove(item)


class AttachedObjects:
    def __init__(self, context, project, scene, asset_path, effect_dependencies=None):
        self.context = context
        self.project = project
        self.scene = scene
        self.tags = Path(project.tags_directory).resolve()
        self.data = Path(project.data_directory).resolve()
        self.folder = Path(asset_path).resolve().relative_to(self.data)
        self.effect_dependencies = effect_dependencies
        self.redirects = effect_dependencies.redirects if effect_dependencies else {}
        self.plans = {}
        self.visiting = set()
        self.generated = {}
        self.failures = {}

    def model_attachments(self, path):
        with read_only_tags(), TagDocument(path, tags_root=self.root, game=self.game, must_exist=True) as model:
            return tuple(attachments_from(model))

    def target_path(self, source):
        name = utils.clean_text(source.stem.casefold(), replace_spaces=True)
        suffix = sha256(source.as_posix().casefold().encode()).hexdigest()[:8]
        asset = f"{name}_{suffix}"
        return self.folder / "attachments" / asset / (asset + source.suffix)

    def build(self, name):
        from blam_tags import BlamTagsError
        origin = bound_origin(self.scene, "template_model")
        path = getattr(self.scene, "template_model", "")
        if not origin and not path:
            return
        self.game = origin["game"] if origin else self.project.game
        if self.game == "halo1":
            utils.print_warning("Halo CE models do not have the variant attachment table")
            return
        self.root = source_root(origin).resolve() if origin else self.tags
        self.root_model = self.folder / (name + ".model")
        self.new_root = not (self.tags / self.root_model).exists()
        try:
            rows = self.model_attachments(origin["path"] if origin else path)
        except (BlamTagsError, OSError, ValueError) as error:
            utils.print_warning(f"Could not read attached objects: {error}")
            return
        self.plans[self.root_model] = rows
        self.redirects[self.root] = {}
        for row in rows:
            self.build_child(row.source)
        if self.failures:
            for source, failure in self.failures.items():
                uses = sorted({row.variant for rows in self.plans.values() for row in rows if row.source == source})
                utils.print_warning(f"Attachment {source} ({', '.join(uses)}): {failure}")
            raise ExportCancelled("One or more attached objects could not be exported. See the attachment errors above.")

    def build_child(self, source):
        from blam_tags import BlamTagsError
        if source in self.generated or source in self.failures:
            return
        if source in self.visiting:
            self.failures[source] = "circular attachment"
            return
        self.visiting.add(source)
        relative = self.target_path(source)
        target = self.tags / relative
        try:
            if target.exists():
                self.validate_child(relative)
                print(f"- Reusing attached object {relative}")
            else:
                with read_only_tags(), ObjectDocument(source, tags_root=self.root, game=self.game, must_exist=True) as obj:
                    model = obj.get_model_tag_path_full()
                    if not model:
                        raise ValueError("source object has no model")
                    rows = self.model_attachments(model)
                    weapons = self.required_weapons(obj)
                self.plans[relative.with_suffix(".model")] = rows
                for weapon in weapons:
                    if not (self.tags / weapon).is_file():
                        self.build_child(weapon)
                        if weapon not in self.generated:
                            raise ValueError(f"required weapon {weapon} is unavailable")
                    self.validate_weapon(self.generated.get(weapon, weapon))
                for row in rows:
                    self.build_child(row.source)
                    if row.source not in self.generated:
                        raise ValueError(f"required attachment for {row.variant} is unavailable")
                print(f"- Building attached object {source}")
                self.export_child(source, relative)
                self.validate_child(relative)
            if source not in self.failures:
                self.generated[source] = relative
                self.redirects[self.root][source] = relative
        except (BlamTagsError, OSError, RuntimeError, ValueError, CalledProcessError) as error:
            self.failures[source] = str(error)
        finally:
            self.visiting.remove(source)

    @staticmethod
    def required_weapons(document):
        field = document.tag.root().field_path("unit/weapons")
        paths = set()
        for row in field.as_block() if field is not None else ():
            ref = document.reference(row, "weapon", skip_unsupported=True)
            if ref and ref.Extension == "weapon":
                relative = Path(ref.RelativePathWithExtension)
                if not relative.anchor and ".." not in relative.parts:
                    paths.add(relative)
        return sorted(paths)

    def validate_weapon(self, relative):
        with read_only_tags(), TagDocument(relative, tags_root=self.tags, game=self.project.game,
                                           must_exist=True) as weapon:
            field = weapon.tag.root().field("barrels")
            for barrel in field.as_block() if field is not None else ():
                for name in ("projectile", "optional secondary projectile"):
                    ref = weapon.reference(barrel, name, skip_unsupported=True)
                    if ref and not ref.IsTagFileAccessible():
                        raise ValueError(f"{relative} needs {ref.RelativePathWithExtension}")

    def validate_child(self, relative):
        with read_only_tags(), ObjectDocument(relative, tags_root=self.tags, game=self.project.game, must_exist=True) as obj:
            model_path = obj.get_model_tag_path_full()
            if not model_path:
                raise ValueError("destination has no model reference")
            with TagDocument(model_path, tags_root=self.tags, game=self.project.game, must_exist=True) as model:
                render = model.reference(model.tag.root(), "render model")
                if not render or not render.IsTagFileAccessible():
                    raise ValueError("destination has no compiled render model")

    def export_child(self, source, relative):
        from . import _export_asset
        from ..tools.importer import NWOImporter
        source_project = ExternalProject(self.root.parent.name, self.root.parent.name, str(self.root.parent),
                                         str(self.root), str(self.root.parent / "data"), self.game,
                                         self.game in {"halo4", "halo2a"})
        with temporary_scene(self.context, self.scene) as scratch:
            nwo, settings = scratch.nwo, scratch.nwo_export
            original_project = utils._external_project
            try:
                utils._external_project = source_project
                with read_only_tags():
                    importer = NWOImporter(self.context)
                    importer.setup_as_asset = True
                    importer.tag_render = importer.tag_markers = importer.tag_collision = importer.tag_physics = True
                    importer.tag_animation = True
                    importer.graph_import_animations = True
                    importer.tag_permutation = "all_permutations"
                    importer.build_control_rig = False
                    objects, _ = importer.import_object([str(self.root / source)], None)
                if not objects:
                    raise ValueError("no source objects could be imported")
            finally:
                utils._external_project = original_project
            for kind in OBJECTS:
                key = "output_" + kind
                if hasattr(nwo, key):
                    setattr(nwo, key, "." + kind == source.suffix)
            folder = self.data / relative.parent
            sidecar = folder / (relative.stem + ".sidecar.xml")
            sidecar_relative = str(sidecar.relative_to(self.data))
            nwo.sidecar_path = sidecar_relative
            settings.export_mode = "FULL"
            settings.export_render = settings.export_collision = settings.export_physics = True
            settings.export_markers = settings.export_skeleton = True
            settings.export_all_permutations = True
            settings.export_animations = "ALL"
            # The ordinary renderer can resolve existing destination shaders
            # or substitute its invalid shader. Child generation must not
            # create shaders under the original asset's tag paths.
            settings.material_export = "NONE"
            settings.generate_imposter = settings.update_lighting_info = settings.lightmap_structure = False
            settings.gr2_writer = self.scene.id_data.nwo_export.gr2_writer
            with imported_templates(nwo, self.project, str(folder), relative.stem, settings,
                                    redirects=self.redirects, defer_model_attachments=True,
                                    effect_dependencies=self.effect_dependencies,
                                    report_sounds=self.effect_dependencies is None):
                _export_asset(self.context, str(sidecar), sidecar_relative, relative.stem, str(folder), nwo, settings,
                              self.project.corinth, False, False)

    def finish(self):
        if not self.plans:
            return
        for model, rows in reversed(self.plans.items()):
            if model == self.root_model and not self.new_root:
                continue
            if rows and (self.tags / model).is_file():
                self.write_links(model, rows)

    def write_links(self, path, rows):
        with TagDocument(path, tags_root=self.tags, game=self.project.game, must_exist=True) as model:
            marker_names = self.markers(model)
            if model.tag.root().field("variants") is None:
                return
            for row in rows:
                target = self.generated.get(row.source)
                if target is None:
                    continue
                if row.parent_marker and row.parent_marker not in marker_names:
                    utils.print_warning(f"Attachment {row.variant}: parent marker {row.parent_marker!r} is missing")
                    continue
                with read_only_tags(), ObjectDocument(target, tags_root=self.tags, game=self.project.game, must_exist=True) as child:
                    with TagDocument(child.get_model_tag_path_full(), tags_root=self.tags, game=self.project.game,
                                     must_exist=True) as child_model:
                        if row.child_marker and row.child_marker not in self.markers(child_model):
                            utils.print_warning(f"Attachment {row.variant}: child marker {row.child_marker!r} is missing")
                            continue
                        if row.child_variant and row.child_variant not in {value(v, "name") for v in variants(child_model)}:
                            utils.print_warning(f"Attachment {row.variant}: child variant {row.child_variant!r} is missing")
                            continue
                field = model.tag.root().field("variants")
                index = next((i for i, variant in enumerate(field.as_block()) if value(variant, "name") == row.variant), None)
                if index is None:
                    index = field.as_block().add()
                    model.tag.root().field("variants").as_block()[index].field("name").set(row.variant)
                self.write_link(model, index, row, target)

    def write_link(self, model, index, row, target):
        def children():
            return model.tag.root().field("variants").as_block()[index].field("objects").as_block()
        for existing in children():
            ref = model.reference(existing, "child object", skip_unsupported=True)
            if (ref and Path(ref.RelativePathWithExtension) in {row.source, target}
                    and value(existing, "parent marker") == row.parent_marker
                    and value(existing, "child marker") == row.child_marker
                    and value(existing, "child variant name") == row.child_variant):
                model.set_reference(existing, "child object", target)
                return
        slot = children().add()
        destination = children()[slot]
        destination.field("parent marker").set(row.parent_marker)
        destination.field("child marker").set(row.child_marker)
        if row.child_variant and destination.field("child variant name"):
            destination.field("child variant name").set(row.child_variant)
        model.set_reference(destination, "child object", target)

    def markers(self, model):
        render = model.reference(model.tag.root(), "render model")
        if not render or not render.IsTagFileAccessible():
            return set()
        with read_only_tags(), TagDocument(render, tags_root=self.tags, game=self.project.game, must_exist=True) as document:
            field = document.tag.root().field("marker groups")
            return {value(row, "name") for row in field.as_block()} if field is not None else set()
