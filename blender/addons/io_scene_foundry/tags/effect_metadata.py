"""Transfer author settings in effect and particle layouts."""
from pathlib import Path

from .backend import TagDocument, read_only_tags
from .template_metadata import portable_name, unique_fields


# These blocks hold editor rows. Runtime GPU tables and compiled shader
# postprocess data are deliberately outside this traversal.
AUTHOR_BLOCKS = {
    "accelerations", "animated parameters", "attached particle systems", "attachments", "beams",
    "detail sounds", "emitters", "events", "locations", "material parameters", "movements",
    "parameters", "parts", "particle attractor/repulsor", "particle clip sphere",
    "particle systems", "particles", "shader parameters", "tracks",
}
REQUIRED_LINK = {
    "attachments": "type",
    "parts": "type",
    "particle systems": "particle",
    "attached particle systems": "particle",
}
ALIASES = {
    "start": "in",
    "end": "out",
    "alternate loop": "alt loop",
    "alternate end": "alt out",
    "particle initial velocity": "particle velocity",
    "particle initial rotation rate": "particle angular velocity",
    "particle movement": "particle physics",
}
ALIASES.update({value: key for key, value in tuple(ALIASES.items())})
POSITIONAL_LINKS = {
    "location": "locations",
    "secondary location (beams)": "locations",
    "loop start event": "events",
    "loop stop event": "events",
    "bind scale to event": "events",
}
SEQUENCE_FIELDS = {"first sequence index", "frame index", "animation rate"}
EXCLUDED = {
    "actual postprocess?", "bounding radius estimate", "collision controller index",
    "custom fog setting index", "inverse lod feather in", "inverse lod feather out",
    "locked options", "locked parameters", "postprocess", "prediction atom index",
    "turbulence controller index", "version", "shader template",
}


class EffectMetadata:
    def __init__(self, transfer):
        self.transfer = transfer
        self.source = transfer.source.tag.root()
        self.target = transfer.target.tag.root
        self.indices = {}

    def index(self, left, right, name):
        if not all("integer" in field.type_name or "block index" in field.type_name
                   for field in (left, right)):
            return
        if isinstance(left.value, int):
            right.set(self.indices.get(POSITIONAL_LINKS[name], {}).get(left.value, -1))
            self.transfer.count += 1

    def table(self, left, get_right, name):
        source = left.as_block()
        if source is None or get_right().as_block() is None:
            return
        required = REQUIRED_LINK.get(name)
        indices = {}
        limit = 8 if (name == "locations" and self.transfer.target.game not in {"halo1", "halo2"}
                      and self.transfer.target.system_path.suffix == ".effect") else len(source)
        for source_index, row in enumerate(source):
            if len(indices) == limit:
                self.transfer.skip("destination effect table is full", name)
                break
            link = row.field(required) if required else None
            value = None
            if required:
                value = self.transfer.reference(link.value, required) if link else None
                if value is None:
                    continue
            index = get_right().as_block().add()

            def target_row():
                return get_right().as_block()[index]

            if required:
                field = target_row().field(required)
                if field is None or field.type_name != "tag reference":
                    get_right().as_block().delete(index)
                    continue
                field.set(value)
                self.transfer.count += 1
            self.visit(row, target_row, omit={required})
            indices[source_index] = index
        return indices

    def halo2_constant(self, left, get_right):
        """Convert the observed scalar constant layout of Halo 2 mapping data."""
        right = get_right()
        source_is_halo2 = self.transfer.source.game == "halo2"
        if source_is_halo2:
            data = bytes(row.fields()[0].value & 255 for row in left.as_block())
        else:
            data = left.as_data()
        if not data:
            return
        expected_size = 28 if source_is_halo2 else 32
        if (len(data) != expected_size or data[0] != 1 or data[2] != 0
                or data[1] & ~(1 if source_is_halo2 else 0x21) or any(data[28:])):
            self.transfer.skip("incompatible curves", left.path)
            return
        if source_is_halo2:
            right.set(data + bytes(4))
        else:
            # Halo 2 serializes the same scalar constants as signed byte rows.
            data = bytes((1, data[1] & 1)) + data[2:28]
            for byte in data:
                index = get_right().as_block().add()
                get_right().as_block()[index].fields()[0].set(byte if byte < 128 else byte - 256)
        self.transfer.count += 1

    @staticmethod
    def part_environments(struct):
        fields = {}
        for field in struct.fields():
            if field.clean_name in {"create in", "violence mode"} and field.type_name.endswith("enum"):
                names = field.options().names
                if "any environment" in names:
                    fields["environment"] = field
                elif "either mode" in names:
                    fields["violence"] = field
        return fields

    def visit(self, source, target, *, omit=()):
        if source is None or target() is None:
            return
        left_fields = unique_fields(source)
        right_names = {name: field.clean_name for name, field in unique_fields(target()).items()}
        if ("halo2" in {self.transfer.source.game, self.transfer.target.game}
                and ("create in" in left_fields or "create in" in right_names)):
            old, new = self.part_environments(source), self.part_environments(target())
            for name in old.keys() & new.keys():
                self.transfer.scalar(old[name], new[name])
            if old and new:
                omit = set(omit) | {"create in", "violence mode"}
        for name, left in left_fields.items():
            if name in omit or name in EXCLUDED:
                continue
            right_name = right_names.get(name) or right_names.get(ALIASES.get(name))
            if right_name is None:
                continue
            right = target().field(right_name)
            if name in POSITIONAL_LINKS:
                self.index(left, right, name)
            elif portable_name(name) or name in SEQUENCE_FIELDS:
                kind = left.type_name
                if kind == right.type_name == "struct":
                    self.visit(left.as_struct(), lambda: target().field(right_name).as_struct())
                elif kind == right.type_name == "block" and name in AUTHOR_BLOCKS:
                    self.table(left, lambda: target().field(right_name), name)
                elif (name == "data" and source.name == target().name == "mapping_function"
                      and {kind, right.type_name} == {"block", "data"}
                      and "halo2" in {self.transfer.source.game, self.transfer.target.game}
                      and self.transfer.source.tag.endian == self.transfer.target.tag.endian):
                    self.halo2_constant(left, lambda: target().field(right_name))
                elif kind != "block" and right.type_name != "block":
                    if name == "fixed random seed" and {kind, right.type_name} <= {"long integer", "dword integer"}:
                        value = left.value & 0xFFFFFFFF
                        if right.type_name == "long integer" and value >= 0x80000000:
                            value -= 0x100000000
                        right.set(value)
                        self.transfer.count += 1
                    else:
                        try:
                            self.transfer.scalar(left, right)
                        except (TypeError, ValueError, OverflowError) as error:
                            self.transfer.skip("incompatible field value", left.path, error)

    def looping_sounds(self):
        source = self.source.field("looping sounds")
        target = self.target().field("looping sounds")
        rows = source.as_block() if source else (self.source,)
        limit = 4 if self.transfer.target.game == "reach" else 2
        for row in rows if rows is not None else ():
            link = row.field("looping sound")
            value = self.transfer.reference(link.value, "looping sound") if link else None
            if value is None:
                continue
            if target:
                block = self.target().field("looping sounds").as_block()
                if len(block) == limit:
                    self.transfer.skip("destination effect table is full", "looping sounds")
                    return
                index = block.add()
                destination = self.target().field("looping sounds").as_block()[index]
            else:
                destination = self.target()
            reference = destination.field("looping sound")
            if reference is None:
                self.transfer.skip("looping sound has no destination field", "looping sound")
                return
            reference.set(value)
            self.transfer.count += 1
            for name in ("location", "bind scale to event"):
                left, right = row.field(name), destination.field(name)
                if left is not None and right is not None:
                    self.index(left, right, name)
            if not target:
                if len(rows) > 1:
                    self.transfer.skip("destination supports one looping sound", "looping sounds")
                return

    def effect(self):
        for name in ("locations", "events"):
            left = self.source.field(name)
            if left and self.target().field(name):
                self.indices[name] = self.table(left, lambda: self.target().field(name), name) or {}
        self.visit(self.source, self.target, omit={"locations", "events", "looping sound",
                                                  "looping sounds", "location", "bind scale to event"})
        self.looping_sounds()
        for name in ("particles", "particle systems"):
            events = self.source.field("events")
            target_events = self.target().field("events")
            if not events or not target_events:
                continue
            for source_index, target_index in self.indices.get("events", {}).items():
                original = events.as_block()[source_index].field(name)
                destination = target_events.as_block()[target_index].field(name)
                if original and len(original.as_block()) and destination is None:
                    self.transfer.skip("no compatible particle emitter layout", name)
                    break

    def particle(self):
        original_model = unique_fields(self.source).get("model")
        if original_model and original_model.type_name == "tag reference" and original_model.value and original_model.value[1]:
            model = unique_fields(self.target()).get("model")
            value = self.transfer.reference(original_model.value, "particle model") if model else None
            if value is None:
                raise ValueError("particle requires a model that could not be exported")
            model.set(value)
            self.transfer.count += 1
        self.visit(self.source, self.target, omit={"model", "actual shader?", "actual material?"})
        if self.transfer.source.game in {"halo1", "halo2"}:
            classic = self.source.field("bitmap") or self.source.field("shader template")
            if classic and classic.type_name == "tag reference" and classic.value and classic.value[1]:
                self.transfer.skip("no compatible particle renderer", classic.clean_name)
        for name, reference in (("actual shader?", "definition"), ("actual material?", "material shader")):
            left, right = self.source.field(name), self.target().field(name)
            if not left:
                continue
            shader = left.as_struct()
            link = shader.field(reference) if shader is not None else None
            if link and link.value and link.value[1]:
                if right:
                    self.renderer(shader, lambda: self.target().field(name).as_struct(), reference)
                else:
                    self.transfer.skip("no compatible particle renderer", name)

    @staticmethod
    def shader_categories(document, relative):
        with read_only_tags(), TagDocument(relative, tags_root=document.tags_root, game=document.game,
                                           must_exist=True, allow_linked_read=True) as definition:
            return {
                row.field("category name").value: [option.field("option name").value
                                                   for option in row.field("options").as_block()]
                for row in definition.tag.root().field("categories").as_block()
            }

    def renderer(self, source, target, reference):
        link = self.transfer.reference(source.field(reference).value, reference)
        if not link:
            self.transfer.skip("no compatible particle renderer", reference)
            return
        target().field(reference).set(link)
        self.transfer.count += 1
        self.visit(source, target, omit={reference, "options"})
        if reference != "definition":
            return
        if self.transfer.target.game in {"halo4", "halo2a"} and not self.source.field("actual material?"):
            self.transfer.skip("no compatible particle renderer", "material shader")
        options = source.field("options")
        if not options or not len(options.as_block()):
            return
        old_path = source.field(reference).value[1] + ".render_method_definition"
        new_path = Path(link[1] + ".render_method_definition")
        try:
            original = self.shader_categories(self.transfer.source, old_path)
            destination = self.shader_categories(self.transfer.target, new_path)
            selected = {
                name: values[option]
                for (name, values), row in zip(original.items(), options.as_block())
                if 0 <= (option := row.field("short").value) < len(values)
            }
            slots = []
            for name, values in destination.items():
                label = selected.get(name)
                if label is not None and label not in values:
                    self.transfer.skip("particle shader options need review", name, label)
                    label = None
                slots.append(values.index(label) if label is not None else 0)
        except (OSError, ValueError) as error:
            self.transfer.skip("particle shader options need review", reference, error)
            return
        for name in selected.keys() - destination.keys():
            if selected[name] != original[name][0]:
                self.transfer.skip("particle shader options need review", name, selected[name])
        for slot in slots:
            index = target().field("options").as_block().add()
            target().field("options").as_block()[index].field("short").set(slot)
        # Resolve the destination engine's compiled shader template from the
        # mapped options when installed. Its GPU data remains in that tag.
        name = "".join(f"_{index}" for index in slots)
        template = new_path.parent / (new_path.stem + "_templates") / (name + ".render_method_template")
        full = (self.transfer.target.tags_root / template).resolve()
        if full.is_relative_to(self.transfer.target.tags_root) and full.is_file():
            postprocess = target().field("postprocess")
            if postprocess:
                index = postprocess.as_block().add()
                row = target().field("postprocess").as_block()[index]
                row.field("shader template").set((self.transfer.target.api.parse_group_tag("rmt2"),
                                                  str(template.with_suffix(""))))
        else:
            self.transfer.skip("particle shader template needs compilation", "shader template", template)

    def apply(self, group):
        if group == "effect":
            self.effect()
        elif group == "particle":
            self.particle()
        else:
            self.visit(self.source, self.target)
