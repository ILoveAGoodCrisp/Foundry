"""Port missing effect dependencies alongside a cross-game asset."""
from hashlib import sha256
from pathlib import Path
from subprocess import CalledProcessError

import bpy

from .. import utils
from ..project import ExternalProject
from ..tags.backend import TagDocument, read_only_tags
from ..tags.template_metadata import MetadataTransfer, unique_fields
from .attached_objects import temporary_scene


EFFECT_TAGS = {".effect", ".particle", ".particle_physics", ".sound_looping"}
PORTABLE_TAGS = EFFECT_TAGS | {".bitmap", ".particle_model"}


class EffectDependencies:
    def __init__(self, context, project, scene, asset_path):
        self.context = context
        self.project = project
        self.scene = scene
        self.tags = Path(project.tags_directory).resolve()
        self.data = Path(project.data_directory).resolve()
        self.folder = Path(asset_path).resolve().relative_to(self.data) / "effects"
        self.redirects = {}
        self.results = {}
        self.visiting = set()
        self.outputs = set()
        self.issues = {}

    def resolve(self, source, target, relative):
        parent = target.system_path.relative_to(self.tags)
        if relative.suffix in PORTABLE_TAGS - {".bitmap"} or (
                relative.suffix == ".bitmap" and target.system_path.suffix in EFFECT_TAGS):
            return self.port(source.tags_root, source.game, relative)
        if target.system_path.suffix in EFFECT_TAGS:
            self.issues.setdefault(parent, set()).add(f"Missing dependency {relative}")
        return None

    def port(self, root, game, relative, destination=None):
        """Initialize a destination effect dependency, including a standalone effect."""
        from blam_tags import BlamTagsError

        root, relative = Path(root).resolve(), Path(relative)
        if (relative.suffix not in PORTABLE_TAGS or relative.anchor or ".." in relative.parts
                or root == self.tags):
            return None
        key = game, root, relative
        if key in self.results:
            return self.results[key]
        if key in self.visiting:
            self.issues.setdefault(relative, set()).add("Circular effect dependency")
            return None
        if destination is None:
            identity = f"{game}/{root}/{relative.with_suffix('')}".casefold()
            digest = sha256(identity.encode("utf8")).hexdigest()[:12]
            name = f"{relative.stem}_{digest}"
            destination = self.folder / name / (name + relative.suffix)
        else:
            destination = Path(destination)
        output = (self.tags / destination).resolve()
        if not output.is_relative_to(self.tags) or output.suffix != relative.suffix:
            raise ValueError(f"Invalid destination for {relative}: {destination}")
        destination = output.relative_to(self.tags)
        if output.is_file():
            self.outputs.add(output)
            self.results[key] = destination
            return destination
        self.visiting.add(key)
        try:
            if relative.suffix == ".particle_model":
                if self.project.game == "halo1":
                    raise ValueError("Halo CE does not support particle models")
                if self.context is None or self.context.window is None:
                    raise ValueError("Particle model export requires a Blender scene")
                self.export_particle_model(root, game, relative, destination)
                if not output.is_file():
                    raise ValueError("Tool produced no particle model")
            elif relative.suffix == ".bitmap":
                self.export_bitmap(root, game, relative, destination)
            else:
                with read_only_tags():
                    original = TagDocument(relative, tags_root=root, game=game, must_exist=True,
                                           allow_linked_read=True)
                with original, TagDocument(output, tags_root=self.tags, game=self.project.game) as target:
                    transfer = MetadataTransfer(original, target, self.redirects.get(root), port_reference=self.resolve)
                    transfer.apply(relative.suffix[1:])
                    for reason in ("no compatible particle emitter layout", "no compatible particle renderer",
                                   "destination supports one looping sound", "looping sound has no destination field",
                                   "particle shader options need review", "particle shader template needs compilation",
                                   "destination effect table is full", "incompatible curves"):
                        if transfer.skipped[reason]:
                            self.issues.setdefault(relative, set()).add(reason.capitalize())
                print(f"- {destination.name}: imported {relative.suffix[1:]} metadata from {game}")
            self.outputs.add(output)
            self.results[key] = destination
            return destination
        except (BlamTagsError, CalledProcessError, OSError, RuntimeError, TypeError, ValueError) as error:
            self.results[key] = None
            self.issues.setdefault(relative, set()).add(str(error))
            return None
        finally:
            self.visiting.remove(key)

    def export_particle_model(self, root, game, relative, destination):
        from . import _export_asset
        from ..tools.importer import NWOImporter

        source_project = self.source_project(root, game, relative)
        with temporary_scene(self.context, self.scene, "Foundry particle model export") as scratch:
            original_project = utils._external_project
            try:
                utils._external_project = source_project
                with read_only_tags():
                    importer = NWOImporter(self.context)
                    importer.setup_as_asset = True
                    if not importer.import_particle_model(str(root / relative)):
                        raise ValueError("No particle meshes could be imported")
            finally:
                utils._external_project = original_project
            nwo, settings = scratch.nwo, scratch.nwo_export
            folder = self.data / destination.parent
            sidecar = folder / (destination.stem + ".sidecar.xml")
            nwo.sidecar_path = str(sidecar.relative_to(self.data))
            settings.export_mode = "FULL"
            settings.export_render = settings.export_all_permutations = True
            settings.material_export = "NONE"
            settings.gr2_writer = self.scene.id_data.nwo_export.gr2_writer
            from ..tags.imported_templates import imported_templates
            with imported_templates(nwo, self.project, str(folder), destination.stem, settings,
                                    redirects=self.redirects, effect_dependencies=self, report_sounds=False):
                _export_asset(self.context, str(sidecar), nwo.sidecar_path, destination.stem,
                              str(folder), nwo, settings, self.project.corinth, False, False)

    def export_bitmap(self, root, game, relative, destination):
        from ..bitmap_color_space import DATA, SRGB, set_bitmap_color_space
        from ..bitmap_usage import resolve_bitmap_usage, set_image_bitmap_type
        from ..tags.imported_templates import remember_templates
        from ..tools.export_bitmaps import export_bitmap

        project = self.source_project(root, game, relative)
        source_data = Path(project.data_directory, relative)
        plate = next((path for ext in (".tif", ".tiff")
                      if (path := source_data.with_suffix(ext)).is_file()), None)
        tiff = (self.data / destination.with_suffix(".tif")).resolve()
        if not tiff.is_relative_to(self.data):
            raise ValueError(f"Bitmap source path is outside the destination project: {tiff}")
        with read_only_tags(), TagDocument(relative, tags_root=root, game=game, must_exist=True,
                                           allow_linked_read=True) as original:
            source = unique_fields(original.tag.root())
            if "usage" not in source or "bitmaps" not in source:
                raise ValueError("Unsupported bitmap layout")
            usage = source["usage"].value
            bitmaps = source["bitmaps"].as_block()
            if not tiff.is_file():
                if plate is not None:
                    pixels = plate.read_bytes()
                else:
                    sequences = source.get("sequences")
                    bitmap_type = unique_fields(bitmaps[0]).get("type") if len(bitmaps) == 1 else None
                    if (bitmap_type is None or bitmap_type.value.casefold() not in {"2d", "2d texture"}
                            or usage.casefold().startswith("sprite") or sequences and len(sequences.as_block())):
                        raise ValueError("Bitmap needs its original TIFF color plate")
                    pixels = original.tag.bitmap_tiff(0)
                tiff.parent.mkdir(parents=True, exist_ok=True)
                tiff.write_bytes(pixels)
            curve = unique_fields(bitmaps[0]).get("curve") if len(bitmaps) else None
            linear = curve is not None and curve.value == "linear"
        image = bpy.data.images.load(str(tiff), check_existing=False)
        try:
            image.alpha_mode = "CHANNEL_PACKED"
            set_bitmap_color_space(image, DATA if linear else SRGB)
            set_image_bitmap_type(image, resolve_bitmap_usage(tiff.stem, usage, self.project.game))
            remember_templates(image, project, root, {"bitmap": relative})
            if export_bitmap(image, bitmaps_data_dir=tiff.parent) != destination:
                raise ValueError("Tool did not export the expected particle bitmap")
        except (CalledProcessError, OSError, RuntimeError, TypeError, ValueError):
            # Bitmap export initializes its tag before Tool compiles the pixels.
            (self.tags / destination).unlink(missing_ok=True)
            raise
        finally:
            bpy.data.images.remove(image)

    @staticmethod
    def source_project(root, game, relative):
        project = utils.project_for_file(root / relative)
        if project and project.game == game and Path(project.tags_directory).resolve() == root:
            return project
        return ExternalProject(root.parent.name, root.parent.name, str(root.parent),
                               str(root), str(root.parent / "data"), game, game in {"halo4", "halo2a"})

    def report(self):
        if self.issues:
            problem_tags = ", ".join(path.name for path in sorted(self.issues)[:4])
            remaining = len(self.issues) - 4
            if remaining > 0:
                problem_tags += f", and {remaining} more"
            utils.print_warning(f"Effect dependencies needing attention ({len(self.issues)} tags): {problem_tags}")
