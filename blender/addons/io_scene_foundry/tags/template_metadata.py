"""Portable, author-edited tag settings. Structural and resource fields require explicit rules."""
from collections import Counter
from functools import cached_property
from pathlib import Path

from .ai import AI_TAG_FAMILIES
from .backend import PROFILES, TagDocument, group_names, read_only_tags


OBJECTS = frozenset("""
biped vehicle giant creature scenery crate equipment weapon projectile device_machine
device_control device_terminal device_dispenser effect_scenery sound_scenery spawner
""".split())
BASES = {"object", "unit", "item", "device", "entity"}
# These are settings outside the geometry, animation and material writers.
SETTINGS = {
    "model": {"disappear distance", "begin fade distance", "animation lod distance",
              "shadow fade distance", "instance disappear distance", "default dialogue",
              "default dialogue female", "default dialogue effect", "shield impact parameter override",
              "1st person shield impact parameter override", "shadow depth compare bias",
              "shadow slope scale bias", "midrange detail disappear distance", "close detail disappear distance"},
    "render_model": {"don't draw over camera cosine angle"},
    "physics_model": {"low freq. deactivation scale", "high freq. deactivation scale",
                      "custom shape radius", "maximum penetration depth scale"},
    "scenario": {"local north", "local sea level", "altitude cap", "sandbox budget",
                 "game performance throttles", "default vehicle set"},
    "decorator_set": {"lighting min scale", "lighting max scale", "light sampling pattern",
                      "translucency", "wavelength x", "wavelength y", "wave speed", "wave frequency",
                      "early cull", "cull block size", "decimation speed", "decimation start distance",
                      "decimate to", "decimation start", "decimation end"},
    "particle_model": {"orientation", "collision effect", "death effect"},
    "sky": {"fog spread distance", "movement scale", "clear color", "global sky rotation"},
    "model_animation_graph": {"limp body node radius"},
    "definitions": {"inheritance flags", "misc graph flags"},
    "variants": {"name", "dialogue", "dialogue sound effect"},
    "regions": {"region name", "sort order"},
    "permutations": {"permutation name", "probability", "flags"},
    "states": {"permutation name", "state", "property flags", "initial probability", "looping effect"},
    "targets": {"flags", "marker name", "size", "cone angle", "targeting relevance", "aoe exclusion radius"},
    "occlusion spheres": {"marker 1 name", "marker 2 name", "radius"},
    "damage": {"flags", "collision damage reporting type", "response damage reporting type"},
    "damage sections": {"name", "flags", "vitality percentage", "minimum stun damage",
                        "stun time", "recharge time", "overcharge time", "overcharge fraction",
                        "pre decay time", "decay time", "shield material name",
                        "recharging effect", "pre recharge effect warn time", "pre recharge effect",
                        "pre recharge abort effect"},
    "material": {"sort offset", "transparent shadow policy"},
    "camera_track": {"flags"},
    "bitmap": {"sprite spacing", "fade factor", "blur", "mip map blur", "tight bounds threshold"},
    "polyart_asset": {"antialiasing extent size"},
}
# Each of these tables can be recreated without copying resource or block indices.
TABLES = {"contact points", "postures", "ai properties", "camera heights", "placement data",
          "attachments", "widgets", "change colors", "initial permutations", "seats",
          "camera tracks", "new hud interfaces", "dialogue variants", "weapons", "objects",
          "foot markers", "gaits", "functions", "interpolation"}
REQUIRED_REFERENCE = {"attachments": "type", "widgets": "type", "camera tracks": "track",
                      "new hud interfaces": "unit hud interface", "dialogue variants": "dialogue",
                      "weapons": "weapon", "objects": "child object"}

STRUCTS = {"default function", "function", "unit camera", "seat acceleration", "camera offset", "camera acceleration",
           "ground physics", "flying physics", "dead physics", "sentinel physics"}
PROTECTED = {"type", "model", "render model", "collision model", "physics", "physics_model",
             "animation graph", "animation", "first person model", "first person animations",
             "import version", "version", "object type", "private flags", "node", "parent",
             "forced shader permutation index", "hud text message index", "default model variant"}
STRINGS = {"string id", "old string id", "string", "long string"}
SCALARS = {"real", "real fraction", "angle", "short integer", "long integer", "char integer",
           "byte integer", "short bounds",
           "real bounds", "angle bounds", "real fraction bounds", "real point 2d", "real point 3d",
           "real vector 2d", "real vector 3d", "real rgb color", "real argb color",
           "real euler angles 2d", "real euler angles 3d"}

# Explicitly metadata-only children. Never recurse into arbitrary schema blocks:
# many of those contain compiler-owned indices, geometry or resource payloads.
DAMAGE_TABLES = {"section damage transfers", "response damage transfers", "section health transfers",
                 "recharge fractions", "recharge speed curve", "rendering", "seat eject"}
SETTINGS.update({
    "instant responses": {"response type", "flags", "flags2", "label", "damage threshold",
        "body threshold flags", "body damage threshold", "transition effect (generic)",
        "transition effect (specific)", "generic effect marker", "specific effect marker",
        "looping effect", "custom response behavior", "custom response label", "response delay",
        "delay effect", "delay effect marker name", "skip fraction", "destroyed child object marker name",
        "total damage threshold", "constraint damage type"},
    "damage effect": {"transition damage effect"},
    "damage effect marker": {"damage effect marker name"},
    "section damage transfers": {"flags", "transfer amount", "transfer function", "seat label"},
    "response damage transfers": {"flags", "transfer amount", "transfer function", "seat label"},
    "section health transfers": {"flags", "transfer amount", "transfer function"},
    "recharge fractions": {"vitality percentage"},
    "rendering": {"3rd person impact parameters", "1st person impact parameters"},
    "seat eject": {"seat label"},
})
SETTINGS["damage sections"] |= {"pre recharge effect marker", "pre recharge abort effect marker"}
SETTINGS["model"] |= {"sky parallax percent"}
SETTINGS["model"] |= {"shadow depth compare bias (dynamic lights)", "shadow slope scale bias (dynamic lights)",
    "prt shadow detail", "prt shadow bounces", "shadow cast override", "shadow receive override"}
SETTINGS["decorator_set"] |= {"shaded dark", "shaded bright"}
SETTINGS["scenario"] |= {"sound effect collection", "subtitles", "objectives", "camera effects",
                         "global screen effect", "global ssao", "atmosphere globals", "performance throttles"}
# Physics structs mix authored gameplay settings with compiled shape blocks. Keep
# these policies separate from the protected physics tag links and resource data.
SETTINGS["character physics"] = {"flags", "height standing", "height crouching", "radius", "mass",
                                 "living material name", "dead material name"}
SETTINGS["vehicle physics"] = {"flags", "ground friction", "ground depth", "ground damp factor",
    "ground moving friction", "ground maximum slope 0", "ground maximum slope 1",
    "maximum normal force contribution", "anti_gravity_bank_lift", "steering_bank_reaction_scale",
    "gravity scale", "maximum update period ticks", "maximum remote update period ticks", "iteration count",
    "maximum update distance", "maximum update period", "maximum remote update period"}
# Empty policies explicitly identify families wholly owned by the normal exporter.
for _family in ("collision_model", "scenario_structure_bsp", "structure_design",
                "scenario_structure_lighting_info", "scenario_lightmap", "cinematic", "cinematic_scene",
                "cinematic_scene_data"):
    SETTINGS[_family] = set()

# Parent-scoped edges prevent identically named blocks (physics, objects, materials,
# rendering, etc.) elsewhere in a tag from acquiring accidental write permission.
CHILDREN = {
    "object": {"multiplayer object", "health packs", "spawn effects", "jetwash", "object abandonment"},
    "character physics": {"ground physics", "flying physics", "dead physics", "sentinel physics"},
    "unit": {"boost", "sync action camera", "campaign metagame bucket", "target tracking",
             "screen effects", "powered seats", "your momma", "acceleration", "lipsync"},
    "seats": {"acceleration", "unit hud interface"},
    "weapons": {"sentry properties"},
    "boost": {"trigger to boost"},
    "unit camera": {"camera obstruction", "camera acceleration", "move stick overrides", "look stick overrides"},
    "sync action camera": {"camera tracks", "camera obstruction", "camera acceleration",
                           "move stick overrides", "look stick overrides"},
    "camera acceleration": {"velocity i", "velocity j", "velocity k", "forward\\back", "left\\right", "up\\down"},
    "weapon": {"weapon aim assist", "player interface", "target tracking", "melee damage parameters", "screen effects",
               "iron sights modifiers", "aim assist modes", "aim swim", "scaleshot parameters"},
    "target tracking": {"tracking types"},
    "magazines": {"magazines"},
    "new triggers": {"autofire", "charging"},
    "barrels": {"firing", "firing error", "accuracy penalties", "first person offset", "firing effects", "eh"},
    "vehicle": {"physics types", "tricks"},
    "vehicle physics": {"anti gravity points", "friction points"},
    "physics types": {"type-human_tank", "type-human_jeep", "type-human_plane", "type-wolverine",
        "type-alien_scout", "type-alien_fighter", "type-turret", "type-mantis", "type-vtol",
        "type-chopper", "type-guardian", "type-jackal-glider", "type-boat", "type-space-fighter", "type-revenant"},
    "engine": {"gears", "load and cruise sound"},
    "gears": {"loaded torque curve", "cruising torque curve"},
    "loaded torque curve": {"function"},
    "cruising torque curve": {"function"},
    "equipment": {"override camera", "multiplayer powerup", "spawner", "proximity mine",
        "moition tracker noise", "motion tracker noise", "showme", "invincibility mode", "tree of life",
        "shapeshifter", "player trait field", "ai trait field", "repulsor field", "iwhbydaddy",
        "laser designation", "super jump", "ammo pack", "power fist", "health pack", "jet pack",
        "hologram", "special weapon", "sprint", "super shield", "invisibility mode"},
    "override camera": {"unit camera"},
    "invincibility mode": {"threshold effects"},
    "player trait field": {"active player traits", "inactive player traits"},
    "ai trait field": {"active ai equipment traits", "inactive ai equipment traits"},
    "active player traits": {"vitality traits", "weapon traits", "movement traits", "appearance traits", "sensor traits"},
    "inactive player traits": {"vitality traits", "weapon traits", "movement traits", "appearance traits", "sensor traits"},
    "active ai equipment traits": {"appearance traits"},
    "inactive ai equipment traits": {"appearance traits"},
    "biped": {"leaping data", "ground fitting data", "movement gates", "movement gates crouching",
              "wall proximity feelers", "lock-on data", "tricks", "vaulting data", "grab biped data",
              "grab object data", "movement hip lean"},
    "grab object data": {"grab object animation sets"},
    "projectile": {"material response", "material responses", "old material responses", "brute grenade", "fire bomb grenade", "conical spread",
                   "your momma", "blah"},
    "crate": {"campaign metagame bucket"},
    "giant": {"buckle-settings"},
    "creature": {"campaign metagame bucket", "big battle weapon fire timing"},
    "sky": {"outdoor fog", "indoor fog", "atmospheric fog", "secondary fog", "sky fog", "patchy fog"},
    "targets": {"lock-on data"},
}
for _vehicle_type in CHILDREN["physics types"]:
    CHILDREN[_vehicle_type] = {"steering control", "turning control", "steering animation", "engine", "boat engine"}
CHILDREN["type-alien_scout"] |= {"engine gravity function", "contrail gravity function"}
# Explicit editor function containers; scalar() still requires the native
# function-data definition and matching byte order before copying curve bytes.
CURVES = {"default function", "function", "trigger to boost", "input mapping function",
    "camera height velocity function", "movement speed to energy rate", "post-invincibility time to shield level function",
    "active vertical velocity damping", "energy to jump", "health given over energy used",
    "thrust to acceleration function", "shimmer to camo function"}
for _parent, _curves in {
    "move stick overrides": {"input mapping function"}, "look stick overrides": {"input mapping function"},
    "biped": {"camera height velocity function"}, "movement gates": {"default function"},
    "movement gates crouching": {"default function"}, "equipment": {"movement speed to energy rate"},
    "invincibility mode": {"post-invincibility time to shield level function", "active vertical velocity damping"},
    "super jump": {"energy to jump"}, "health pack": {"health given over energy used"},
    "jet pack": {"thrust to acceleration function"}, "hologram": {"shimmer to camo function"},
}.items():
    CHILDREN.setdefault(_parent, set()).update(_curves)
SPECIAL = set().union(*CHILDREN.values()) | {"barrels", "new triggers", "magazines"}
# Containers belonging to compilation or separate, explicit adapters. Other
# populated object subtrees must be reported rather than silently disappearing.
EXCLUDED_OBJECT_CONTAINERS = {"early mover obb", "runtime interpolator functions", "hull surfaces",
    "more damn nodes", "predicted resources", "physics", "havok vehicle physics", "magazines", "barrels", "new triggers"}
# These pairs are documented aliases in the tag definitions. Keep them scoped
# to their parent records because some labels are reused elsewhere.
FIELD_ALIASES = {
    "object": (("acceleration scale", "horizontal acceleration scale"),),
    "ground fitting data": (("root offset max scale", "root offset max scale idle"),),
    "your momma": (("assassination damage", "assassination ragdoll damage"),),
    "projectile": (("material responses", "old material responses"),),
}
# All model schemas with material slots have this block limit.
MODEL_MATERIAL_LIMIT = 32


def unique_fields(struct):
    fields = {}
    # Some H2 schema-only structs are declared but have no instantiated layout.
    if struct is None:
        return fields
    for field in struct.fields():
        name = field.clean_name.casefold().strip()
        if name and field.type_name != "custom":
            fields[name] = None if name in fields else field
    return {name: field for name, field in fields.items() if field is not None}


def portable_name(name):
    return name not in PROTECTED and not any(
        word in name for word in ("runtime", "checksum", "index", "indices", "unused", "reserved"))


def option_names(options):
    names = {}
    for label in options.names:
        key = label.casefold().strip()
        if key and not key.startswith(("runtime", "unused", "reserved", "orphan from postprocess")):
            names[key] = label if key not in names else None
    return {key: label for key, label in names.items() if label is not None}


def inherited(struct):
    result = {}
    for name, field in unique_fields(struct).items():
        if name in BASES and field.type_name == "struct":
            for key, values in inherited(field.as_struct()).items():
                result.setdefault(key, []).extend(values)
        else:
            result.setdefault(name, []).append(field)
    return result


class MetadataTransfer:
    def __init__(self, source, target, redirects=None, *, initialize_model_materials=False,
                 defer_model_attachments=False, port_reference=None):
        self.source = source
        self.target = target
        self.redirects = redirects or {}
        self.initialize_model_materials = initialize_model_materials
        self.defer_model_attachments = defer_model_attachments
        self.port_reference = port_reference
        self.count = 0
        self.skipped = Counter()
        self.issues = []

    def skip(self, reason, field, value=None):
        self.skipped[reason] += 1
        detail = f"{field}: {reason}"
        if value is not None:
            detail += f" ({value})"
        if detail not in self.issues:
            self.issues.append(detail)

    @cached_property
    def markers(self):
        if self.target.system_path.suffix == ".model":
            render = self.target.reference(self.target.tag.root(), "render model")
            if not render or not render.IsTagFileAccessible():
                return set()
            return self.render_markers(render.RelativePathWithExtension)
        fields = inherited(self.target.tag.root())
        links = fields.get("model", [])
        if len(links) != 1:
            if self.target.system_path.suffix in {".model_animation_graph", ".model_animations"}:
                sibling = self.target.system_path.with_suffix(".gbxmodel" if self.target.game == "halo1" else ".render_model")
                if sibling.is_file():
                    return self.render_markers(sibling)
            return set()
        value = links[0].value
        if not value or not value[1]:
            return set()
        code = self.target.api.format_group_tag(value[0]).rstrip()
        suffix = group_names(self.target.definitions / PROFILES[self.target.game] / "_meta.json").get(code)
        if not suffix:
            return set()
        path = Path(value[1] + "." + suffix)
        if not (self.target.tags_root / path).is_file():
            return set()
        with read_only_tags():
            if self.target.game != "halo1":
                with TagDocument(path, tags_root=self.target.tags_root, game=self.target.game,
                                 must_exist=True) as model:
                    render = model.reference(model.tag.root(), "render model")
                    if not render or not render.IsTagFileAccessible():
                        return set()
                    path = render.RelativePathWithExtension
        return self.render_markers(path)

    def render_markers(self, path):
        with read_only_tags(), TagDocument(path, tags_root=self.target.tags_root, game=self.target.game,
                                            must_exist=True) as render:
            groups = render.tag.root().field("marker groups") or render.tag.root().field("markers")
            if groups:
                return {row.field("name").value for row in groups.as_block() if row.field("name")}
        return set()

    def reference(self, value, field="reference"):
        if not value or not value[1]:
            return None
        code, path = value
        group = self.source.api.format_group_tag(code).rstrip()

        def extension(document):
            return group_names(document.definitions / PROFILES[document.game] / "_meta.json").get(group)
        suffix = extension(self.target)
        if not suffix or suffix != extension(self.source):
            self.skip("unsupported reference types", field, f"{path} [{group}]")
            return None
        original = Path(path + "." + suffix)
        if not original.is_absolute() and not original.drive and ".." not in original.parts:
            candidates = [self.redirects.get(original, original)]
            # Ported effects and other local dependencies may already be present
            # next to the new asset while retaining their source subfolder.
            source_folder = Path(self.source.path).parent
            if original not in self.redirects and source_folder != Path(".") and original.is_relative_to(source_folder):
                candidates.append(Path(self.target.path).parent / original.relative_to(source_folder))
            for relative in dict.fromkeys(candidates):
                full = (self.target.tags_root / relative).resolve()
                if full.suffix.casefold() == "." + suffix and full.is_relative_to(self.target.tags_root) and full.is_file():
                    return code, str(relative.with_suffix(""))
            if suffix == "sound":
                # Keep authored sound paths for manual recreation in the destination.
                return code, str(original.with_suffix(""))
            if self.port_reference:
                relative = self.port_reference(self.source, self.target, original)
                if relative:
                    return code, str(relative.with_suffix(""))
        self.skip("unresolved references", field, original)
        return None

    def scalar(self, left, right):
        kind = left.type_name
        if kind.endswith("flags") and right.type_name.endswith("flags"):
            source = left.options()
            target = right.options()
            if not source or not target:
                return
            target_names = option_names(target)
            section_flags = "damage sections" in left.path and "damage sections" in right.path
            for key, label in option_names(source).items():
                if section_flags and key not in target_names:
                    key = {"heatshottable": "headshot", "headshot": "heatshottable"}.get(key, key)
                if key in target_names:
                    right.set_flag(target_names[key], left.get_flag(label))
                    self.count += 1
                elif left.get_flag(label):
                    self.skip("flags without destination equivalent", left.clean_name, label)
            return
        if kind.endswith("enum") and right.type_name.endswith("enum"):
            value = left.value
            if not isinstance(value, str) or not right.options():
                return
            value = option_names(right.options()).get(value.casefold().strip())
            if value is None:
                self.skip("enum without destination equivalent", left.clean_name, left.value)
                return
        elif kind in STRINGS and right.type_name in STRINGS:
            value = left.value
            if not isinstance(value, str):
                return
        elif ((left.clean_name.casefold(), right.clean_name.casefold()) in {
                ("damage threshold", "damage threshold"), ("detail fade factor", "fade factor"),
                ("fade factor", "detail fade factor"), ("detail fade factor", "detail fade factor")}
              and {kind, right.type_name} <= {"real", "real fraction"}):
            value = left.value
        elif kind != right.type_name:
            self.skip("incompatible field types", left.clean_name, f"{kind} -> {right.type_name}")
            return
        elif kind == "data" and left.is_function_data() and right.is_function_data():
            # Only editor curves with a common encoding can share their serialised values.
            if (self.source.tag.endian != self.target.tag.endian
                    or left.data_definition_name != right.data_definition_name):
                self.skipped["incompatible curves"] += 1
                return
            if left.as_data():
                left.as_function()
                right.copy_value_from(left)
                right.as_function()
                self.count += 1
            return
        elif kind == "tag reference":
            value = self.reference(left.value, left.clean_name)
            if value is None:
                return
        elif kind in SCALARS:
            value = left.value
        else:
            return
        right.set(value)
        self.count += 1

    def table(self, left, get_right, name):
        if name == "objects" and self.defer_model_attachments:
            return
        rows = left.as_block()
        target = get_right().as_block()
        if len(target):
            if len(rows):
                self.skip("preserved populated destination tables", name)
            return
        if name == "functions" and "halo1" in {self.source.game, self.target.game}:
            return
        for row in rows:
            required = REQUIRED_REFERENCE.get(name)
            if required:
                link = row.field(required)
                if not link or link.type_name != "tag reference" or not self.reference(link.value):
                    continue
            markers = [row.field(key) for key in ("marker name", "marker", "foot marker name", "ankle marker name")]
            missing = [f.value for f in markers if f and f.value and f.value not in self.markers]
            if missing and name != "seats":
                self.skip("missing markers", name, ", ".join(missing))
                continue
            index = get_right().as_block().add()
            before = self.count
            skipped_curves = self.skipped["incompatible curves"]
            self.visit(row, lambda: get_right().as_block()[index], name)
            if ((self.count == before and name not in CHILDREN["physics types"])
                    or self.skipped["incompatible curves"] != skipped_curves):
                self.count = before
                get_right().as_block().delete(index)

    def variant_rows(self, source, get_target, group, allowed):
        # Restrict region and permutation names to the newly compiled render model.
        keys = {"variants": "name", "regions": "region name", "permutations": "permutation name",
                "states": "permutation name"}
        children = {"variants": "regions", "regions": "permutations", "permutations": "states"}
        for row in source:
            name = row.field(keys[group]).value
            if group != "variants" and name not in allowed and (name or group == "regions"):
                self.skipped["missing render names"] += 1
                continue
            index = get_target().add()

            def current():
                return get_target()[index]

            self.visit(row, current, group)
            child = children.get(group)
            if child and row.field(child) and current().field(child):
                self.variant_rows(row.field(child).as_block(), lambda: current().field(child).as_block(),
                                  child, allowed[name] if group == "regions" else allowed)
            if group == "regions":
                # All variants are created in source order, including empty variants.
                limit = len(self.source.tag.root().field("variants").as_block())
                parent = row.field("parent variant")
                target = current().field("parent variant")
                if parent and target:
                    target.set(parent.value if 0 <= parent.value < limit else -1)

    def variants(self):
        original = self.source.tag.root().field("variants")
        destination = self.target.tag.root().field("variants")
        if not original or not destination or len(destination.as_block()) or not len(original.as_block()):
            return
        render = self.target.reference(self.target.tag.root(), "render model")
        if not render or not render.IsTagFileAccessible():
            return
        with read_only_tags(), TagDocument(render, tags_root=self.target.tags_root, game=self.target.game,
                                            must_exist=True) as model:
            regions = {region.field("name").value: {p.field("name").value
                       for p in region.field("permutations").as_block()}
                       for region in model.tag.root().field("regions").as_block()}
        self.variant_rows(original.as_block(), lambda: self.target.tag.root().field("variants").as_block(),
                          "variants", regions)

    @staticmethod
    def damage_layouts(root):
        compact = root.field("damage info")
        legacy = root.field("new damage info")
        return compact.as_struct() if compact else None, legacy.as_block() if legacy else None

    @staticmethod
    def damage_fields(root, section):
        nested = root.field(section)
        if nested:
            return unique_fields(nested.as_struct())
        # Halo 2 serializes the body and shield settings in one struct.
        fields = root.fields()
        names = [field.clean_name.casefold() for field in fields]
        if "maximum shield vitality" not in names:
            return {}
        vitality = "maximum vitality" if section == "body" else "maximum shield vitality"
        if vitality not in names:
            return {}
        start = names.index(vitality)
        following = (("shield damaged first person shader", "maximum shield vitality")
                     if section == "body" else ("damage sections",))
        end = next((i for i in range(start + 1, len(fields)) if names[i] in following), len(fields))
        return dict(zip(names[start:end], fields[start:end]))

    @cached_property
    def render_regions(self):
        render = self.target.reference(self.target.tag.root(), "render model")
        if not render or not render.IsTagFileAccessible():
            return set()
        with read_only_tags(), TagDocument(render, tags_root=self.target.tags_root,
                                           game=self.target.game, must_exist=True) as document:
            regions = document.tag.root().field("regions")
            return {row.field("name").value for row in regions.as_block()} if regions else set()

    @cached_property
    def physics_constraints(self):
        physics = self.target.reference(self.target.tag.root(), "physics_model")
        if not physics or not physics.IsTagFileAccessible():
            return set()
        names = set()
        with read_only_tags(), TagDocument(physics, tags_root=self.target.tags_root,
                                           game=self.target.game, must_exist=True) as document:
            for table in ("hinge constraints", "ragdoll constraints", "limited hinge constraints",
                          "ball and socket constraints", "stiff spring constraints", "prismatic constraints"):
                block = document.tag.root().field(table)
                for row in block.as_block() if block else ():
                    bodies = row.field("constraint bodies")
                    field = (bodies.as_struct() if bodies else row).field("name")
                    if field and field.value:
                        names.add(field.value)
        return names

    def named_value(self, left, right, allowed):
        if not left or not left.value:
            return
        if not right:
            self.skip("fields without destination equivalent", left.path, left.value)
            return
        if left.value in allowed:
            self.scalar(left, right)
        else:
            self.skip("unmatched destination names", left.clean_name, left.value)

    @staticmethod
    def block_names(root, name):
        field = root.field(name)
        return [row.field("name").value if row.field("name") else None
                for row in field.as_block()] if field else []

    def damage_children(self, source, get_target, old_names, new_names):
        for name in DAMAGE_TABLES:
            original = source.field(name)
            if not original or not len(original.as_block()):
                continue
            if not get_target().field(name):
                self.skip("fields without destination equivalent", name, len(original.as_block()))
                continue
            if len(get_target().field(name).as_block()):
                continue
            for row in original.as_block():
                index = get_target().field(name).as_block().add()

                def current():
                    return get_target().field(name).as_block()[index]

                self.visit(row, current, name)
                if current().field("damage section"):
                    self.remap_index(row.field("damage section"), current().field("damage section"),
                                     old_names, new_names)
                # Curves are author data, but only share a verified encoding.
                if name == "recharge speed curve":
                    left = row.field("Mapping")
                    right = current().field("Mapping")
                    if left and right:
                        self.visit(left.as_struct(), lambda: current().field("Mapping").as_struct(), "function")

    def response_regions(self, source, get_target):
        transitions = source.field("region_transitions")
        if transitions:
            pairs = [(row.field("region"), row.field("new state")) for row in transitions.as_block()]
        else:
            pairs = [(source.field("region" + suffix), source.field("new state" + suffix))
                     for suffix in ("", " (secondary)")]
        slot = 0
        for region, state in pairs:
            if not region or not region.value:
                continue
            if region.value not in self.render_regions:
                self.skip("unmatched destination names", "damage response region", region.value)
                continue
            if get_target().field("region_transitions"):
                index = get_target().field("region_transitions").as_block().add()
                target = get_target().field("region_transitions").as_block()[index]
                self.scalar(region, target.field("region"))
                if state:
                    self.scalar(state, target.field("new state"))
            else:
                suffix = "" if slot == 0 else " (secondary)"
                if slot > 1 or not get_target().field("region" + suffix):
                    self.skip("fields without destination equivalent", "damage response region", region.value)
                    continue
                self.scalar(region, get_target().field("region" + suffix))
                if state:
                    self.scalar(state, get_target().field("new state" + suffix))
            slot += 1

    def damage_responses(self, source, get_target, old_names, new_names):
        original = source.field("instant responses")
        if not original or not len(original.as_block()):
            return
        if not get_target().field("instant responses"):
            self.skip("fields without destination equivalent", "instant responses")
            return
        if len(get_target().field("instant responses").as_block()):
            return
        for row in original.as_block():
            index = get_target().field("instant responses").as_block().add()

            def current():
                return get_target().field("instant responses").as_block()[index]

            self.visit(row, current, "instant responses")
            # H4 split response flags into two words. Match labels across both
            # words rather than assuming their bit positions or word survived.
            destinations = {}
            for name in ("flags", "flags2"):
                field = current().field(name)
                if field and field.options():
                    for key, label in option_names(field.options()).items():
                        destinations[key] = (field, label)
            for name in ("flags", "flags2"):
                field = row.field(name)
                if not field or not field.options():
                    continue
                for key, label in option_names(field.options()).items():
                    if key in destinations:
                        target, target_label = destinations[key]
                        target.set_flag(target_label, field.get_flag(label))
                        self.count += 1
                    elif field.get_flag(label):
                        self.skip("flags without destination equivalent", "instant responses", label)
            # These fields changed labels and scalar storage, not units.
            for aliases in (("transition effect (generic)", "transition effect"),
                            ("generic effect marker", "effect marker name")):
                left = next((row.field(n) for n in aliases if row.field(n)), None)
                right = next((current().field(n) for n in aliases if current().field(n)), None)
                if left and right:
                    self.scalar(left, right)
            left, right = row.field("damage threshold"), current().field("damage threshold")
            if left and right and left.type_name != right.type_name and {left.type_name, right.type_name} <= {"real", "real fraction"}:
                right.set(left.value)
                self.count += 1
            for name in ("damage effect", "damage effect marker"):
                if row.field(name) and current().field(name):
                    self.visit(row.field(name).as_struct(), lambda: current().field(name).as_struct(), name)
            self.response_regions(row, current)
            self.damage_children(row, current, old_names, new_names)
            left, right = row.field("destroy instance group"), current().field("destroy instance group")
            if right:
                self.remap_index(left, right, self.block_names(self.source.tag.root(), "instance groups"),
                                 self.block_names(self.target.tag.root(), "instance groups"))
            constraint = row.field("constraint/group name") or row.field("constraint\\group name")
            if constraint and constraint.value:
                destination = current().field("constraint/group name") or current().field("constraint\\group name")
                self.named_value(constraint, destination, self.damage_constraint_names())
            seats = row.field("seat eject")
            seat = row.field("ejecting seat label")
            if seat and seat.value:
                if current().field("ejecting seat label"):
                    self.scalar(seat, current().field("ejecting seat label"))
                elif current().field("seat eject"):
                    i = current().field("seat eject").as_block().add()
                    self.scalar(seat, current().field("seat eject").as_block()[i].field("seat label"))
            elif seats and len(seats.as_block()) and current().field("ejecting seat label"):
                self.scalar(seats.as_block()[0].field("seat label"), current().field("ejecting seat label"))
                if len(seats.as_block()) > 1:
                    self.skip("fields without destination equivalent", "additional ejecting seats", len(seats.as_block()) - 1)

    def damage_constraint_names(self):
        names = set(self.physics_constraints)
        compact, legacy = self.damage_layouts(self.target.tag.root())
        for record in ([compact] if compact is not None else []) + list(legacy or ()):
            field = record.field("damage constraints")
            for row in field.as_block() if field else ():
                for label in ("damage constraint name", "damage constraint group name"):
                    value = row.field(label)
                    if value and value.value:
                        names.add(value.value)
        return names

    def damage_auxiliary(self, source, get_target):
        """Named constraint/seat rules; never copy runtime constraint or node slots."""
        for name in ("damage constraints", "damage seats"):
            original = source.field(name)
            if not original or not len(original.as_block()):
                continue
            destination = get_target().field(name)
            if not destination:
                self.skip("fields without destination equivalent", name)
                continue
            if len(destination.as_block()):
                self.skip("preserved populated destination tables", name)
                continue
            for row in original.as_block():
                constraint = row.field("physics model constraint name")
                if constraint and constraint.value not in self.physics_constraints:
                    self.skip("unmatched destination names", name, constraint.value)
                    continue
                index = get_target().field(name).as_block().add()
                def current():
                    return get_target().field(name).as_block()[index]
                # These two reviewed records contain scalar author settings plus
                # engine caches. The latter are excluded by portable_name().
                for label, field in unique_fields(row).items():
                    right = current().field(field.clean_name)
                    if portable_name(label) and field.type_name not in {"block", "struct", "data", "custom"}:
                        if right:
                            self.scalar(field, right)
                        else:
                            self.skip("fields without destination equivalent", field.path)
                regions = row.field("region-specific-damage")
                if not regions:
                    continue
                if not current().field("region-specific-damage"):
                    if len(regions.as_block()):
                        self.skip("fields without destination equivalent", regions.path)
                    continue
                for region in regions.as_block():
                    region_name = region.field("damage region name")
                    if not region_name or region_name.value not in self.render_regions:
                        self.skip("unmatched destination names", "seat damage region", region_name.value if region_name else "")
                        continue
                    i = current().field("region-specific-damage").as_block().add()
                    for label, field in unique_fields(region).items():
                        right = current().field("region-specific-damage").as_block()[i].field(field.clean_name)
                        if portable_name(label) and right:
                            self.scalar(field, right)

    def copy_damage_record(self, source, get_target, compact):
        fields = ("maximum vitality", "minimum stun damage", "stun time", "recharge time",
                  "recharge fraction", "maximum shield vitality", "global shield material name",
                  "shield overcharge fraction", "shield overcharge time", "shield damaged threshold",
                  "shield damaged effect", "shield depleted effect", "shield recharging effect")
        self.visit(source, get_target, "damage")
        body = self.damage_fields(source, "body")
        if compact:
            left = body.get("maximum vitality") or source.field("maximum vitality")
            right = get_target().field("maximum vitality")
            if left and right:
                self.scalar(left, right)
            # The old global health/shield recharge rules cannot be assigned to
            # a new named section without changing their meaning. Keep their
            # legacy representation and report this active-layout limitation.
            for section in ("body", "shield"):
                for name, field in self.damage_fields(source, section).items():
                    if name != "maximum vitality" and portable_name(name) and field.value:
                        self.skip("legacy damage rules require a named section mapping", section + "/" + name)
        else:
            for section in ("body", "shield"):
                left = self.damage_fields(source, section)
                right = self.damage_fields(get_target(), section)
                for name in fields:
                    if name in left and name in right:
                        self.scalar(left[name], right[name])
                    elif name in left:
                        self.skip("fields without destination equivalent", section + "/" + name)
            if source.field("maximum vitality") and not body:
                target_body = self.damage_fields(get_target(), "body")
                if "maximum vitality" in target_body:
                    self.scalar(source.field("maximum vitality"), target_body["maximum vitality"])
        indirect = source.field("indirect material name") or source.field("global indirect material name")
        destination = get_target().field("indirect material name") or get_target().field("global indirect material name")
        if indirect and destination:
            self.scalar(indirect, destination)

        # Constraints must exist before a response can resolve a group label.
        self.damage_auxiliary(source, get_target)

        original = source.field("damage sections")
        if not original or not get_target().field("damage sections"):
            return
        old_names = self.damage_section_names(source)
        if not len(get_target().field("damage sections").as_block()):
            # Allocate every section before resolving cross-section references.
            for row in original.as_block():
                index = get_target().field("damage sections").as_block().add()
                self.visit(row, lambda: get_target().field("damage sections").as_block()[index], "damage sections")
            new_names = self.damage_section_names(get_target())
            for index, row in enumerate(original.as_block()):
                def current():
                    return get_target().field("damage sections").as_block()[index]
                self.named_value(row.field("resurrection restored region name"),
                                 current().field("resurrection restored region name"), self.render_regions)
                self.damage_responses(row, current, old_names, new_names)
                self.damage_children(row, current, old_names, new_names)
        new_names = self.damage_section_names(get_target())
        for name in ("indirect damage section", "shielded state damage section"):
            left = source.field(name)
            right = get_target().field(name)
            if right:
                self.remap_index(left, right, old_names, new_names)

    def damage_settings(self):
        source_compact, source_legacy = self.damage_layouts(self.source.tag.root())
        target_compact, target_legacy = self.damage_layouts(self.target.tag.root())
        if source_legacy and len(source_legacy) and target_legacy and len(target_legacy):
            self.skip("preserved populated destination tables", "new damage info")
        if source_legacy is not None and len(source_legacy) and target_legacy is not None and not len(target_legacy):
            for record in source_legacy:
                index = self.damage_layouts(self.target.tag.root())[1].add()
                self.copy_damage_record(record, lambda: self.damage_layouts(self.target.tag.root())[1][index],
                                        compact=False)
        elif source_compact is not None and target_legacy is not None and not len(target_legacy):
            index = target_legacy.add()
            self.copy_damage_record(source_compact, lambda: self.damage_layouts(self.target.tag.root())[1][index],
                                    compact=False)
        if target_compact is None:
            return

        def get_target():
            return self.damage_layouts(self.target.tag.root())[0]

        if self.damage_section_names(get_target()):
            self.skip("preserved populated destination tables", "damage info/damage sections")
            return
        if source_compact is not None and (self.damage_section_names(source_compact)
                                           or source_compact.field("maximum vitality").value):
            self.copy_damage_record(source_compact, get_target, compact=True)
        elif source_legacy is not None and len(source_legacy):
            self.copy_damage_record(source_legacy[0], get_target, compact=True)

    @staticmethod
    def damage_section_names(root):
        field = root.field("damage sections")
        if not field:
            return []
        return [row.field("name").value if row.field("name") else None for row in field.as_block()]

    def remap_index(self, left, right, old_names, new_names):
        index = left.value if left else -1
        key = old_names[index] if isinstance(index, int) and 0 <= index < len(old_names) else None
        if key and old_names.count(key) == new_names.count(key) == 1:
            right.set(new_names.index(key))
            self.count += 1
        else:
            right.set(-1)
            if isinstance(index, int) and index >= 0:
                self.skip("unmatched model indices", right.clean_name, key or index)

    @staticmethod
    def index_names(root, name):
        if name == "damage section":
            field = root.field("damage info")
            if field and field.type_name == "struct":
                names = MetadataTransfer.damage_section_names(field.as_struct())
                if names:
                    return names
            field = root.field("new damage info")
            return MetadataTransfer.damage_section_names(field.as_block()[0]) if field and len(field.as_block()) else []
        field = root.field("variants")
        if not field:
            return []
        return [row.field("name").value if row.field("name") else None for row in field.as_block()]

    def model_tables(self):
        source = self.source.tag.root()
        for group in ("targets", "occlusion spheres"):
            original = source.field("model targets") if group == "targets" else None
            original = original or source.field(group)
            name = "model targets" if group == "targets" and self.target.tag.root().field("model targets") else group

            def output():
                return self.target.tag.root().field(name).as_block()

            if not original or not self.target.tag.root().field(name) or len(output()):
                continue
            for row in original.as_block():
                labels = ("marker name",) if group == "targets" else ("marker 1 name", "marker 2 name")
                if any(row.field(label) and row.field(label).value and row.field(label).value not in self.markers
                       for label in labels):
                    self.skipped["missing markers"] += 1
                    continue
                index = output().add()
                self.visit(row, lambda: output()[index], group)
                for link in ("variant", "damage section"):
                    left = row.field(link)
                    right = output()[index].field(link)
                    if not left or not right:
                        continue
                    self.remap_index(left, right, self.index_names(source, link),
                                     self.index_names(self.target.tag.root(), link))

    @staticmethod
    def model_material_slots(root, table):
        field = root.field(table)
        return [row.field("material name").value for row in field.as_block()] if field else []

    @staticmethod
    def material_damage_sections(root, table):
        # Reach's legacy table and active table have distinct index domains.
        compact, legacy = MetadataTransfer.damage_layouts(root)
        if table == "model materials":
            record = compact
        else:
            record = legacy[0] if legacy else None
        return MetadataTransfer.damage_section_names(record) if record is not None else []

    def initialize_collision_material_slots(self, table, source_names):
        """Complete the active table from the destination collision compiler's names."""
        root = self.target.tag.root()
        reference = self.target.reference(self.target.tag.root(), "collision model")
        names = []
        if reference and reference.IsTagFileAccessible():
            try:
                with read_only_tags(), TagDocument(reference, tags_root=self.target.tags_root, game=self.target.game,
                                                    must_exist=True) as collision:
                    materials = collision.tag.root().field("materials")
                    if materials:
                        names = [row.field("name").value for row in materials.as_block()]
            except (OSError, ValueError, self.target.api.TagReadError):
                self.skip("unreadable destination collision materials", reference.RelativePathWithExtension)
        names.extend(self.model_material_slots(root, "materials old"))
        existing = set(self.model_material_slots(root, table))
        for name in dict.fromkeys(names):
            if not name or name in existing or name not in source_names:
                continue
            block = self.target.tag.root().field(table).as_block()
            if len(block) >= MODEL_MATERIAL_LIMIT:
                self.skip("destination material table is full", self.target.path, name)
                break
            index = block.add()
            row = self.target.tag.root().field(table).as_block()[index]
            row.field("material name").set(name)
            row.field("damage section").set(-1)
            self.count += 1
            existing.add(name)

    def model_material_settings(self):
        """Apply author settings without moving the material slots Tool created."""
        tables = ("model materials", "materials old", "materials")
        source = self.source.tag.root()
        source_slots = {table: self.model_material_slots(source, table) for table in tables}
        source_slots = {table: names for table, names in source_slots.items() if names}
        if not source_slots:
            return
        root = self.target.tag.root()
        active = next((table for table in ("model materials", "materials") if root.field(table)), None)
        if active and (self.initialize_model_materials or self.target.tag_is_new):
            source_names = {name for names in source_slots.values() for name in names}
            self.initialize_collision_material_slots(active, source_names)
        for table in tables:
            target = self.target.tag.root()
            target_names = self.model_material_slots(target, table)
            if not target_names:
                continue
            target_sections = self.material_damage_sections(target, table)
            source_tables = list(source_slots)
            if table in source_tables:
                source_tables.remove(table)
                source_tables.insert(0, table)
            for index, name in enumerate(target_names):
                if not name or target_names.count(name) != 1:
                    continue
                original = next((key for key in source_tables if name in source_slots[key]), None)
                if not original or source_slots[original].count(name) != 1:
                    continue
                row = source.field(original).as_block()[source_slots[original].index(name)]
                destination = target.field(table).as_block()[index]
                for label in ("global material name", "material type"):
                    left, right = row.field(label), destination.field(label)
                    if left and right:
                        self.scalar(left, right)
                left, right = row.field("damage section"), destination.field("damage section")
                if left and right and target_sections:
                    self.remap_index(left, right, self.material_damage_sections(source, original), target_sections)

    def weapon_tables(self):
        source = self.source.tag.root()
        names = ("magazines", "barrels", "new triggers")
        # These are author tables with ordinal links, not compiled mesh indices.
        # Preserve all rows in order so links have an explicit source -> new-row map.
        if any(self.target.tag.root().field(n) and len(self.target.tag.root().field(n).as_block()) for n in names):
            return
        maps = {}
        for name in names:
            original = source.field(name)
            if not original or not len(original.as_block()):
                continue
            if not self.target.tag.root().field(name):
                self.skip("fields without destination equivalent", "weapon/" + name)
                continue
            maps[name] = {}
            for old_index, row in enumerate(original.as_block()):
                index = self.target.tag.root().field(name).as_block().add()
                maps[name][old_index] = index
                self.visit(row, lambda: self.target.tag.root().field(name).as_block()[index], name)
        for table, links in (("barrels", {"magazine": "magazines"}),
                             ("new triggers", {"primary barrel": "barrels", "secondary barrel": "barrels"})):
            for old_index, index in maps.get(table, {}).items():
                source_row = source.field(table).as_block()[old_index]
                target_row = self.target.tag.root().field(table).as_block()[index]
                for name, linked_table in links.items():
                    left, right = source_row.field(name), target_row.field(name)
                    if not right:
                        continue
                    value = left.value if left else -1
                    mapped = maps.get(linked_table, {}).get(value, -1)
                    right.set(mapped)
                    self.count += 1
                    if value >= 0 and mapped < 0:
                        self.skip("unmatched weapon table indices", table + "/" + name, value)

    def bitmap_processing(self):
        # CE places these editor settings in structs. Pixel/color-plate blocks,
        # format selection and compression continue to belong to the bitmap writer.
        aliases = (("fade factor", "detail fade factor", "processing/detail fade factor"),
                   ("blur", "blur filter size", "more processing/blur filter size"),
                   ("sprite spacing", "sprite spacing", "sprite processing/spacing"))
        for modern, halo2, classic in aliases:
            paths = {"halo1": classic, "halo2": halo2}
            left_path = paths.get(self.source.game, modern)
            right_path = paths.get(self.target.game, modern)
            left = self.source.tag.root().field_path(left_path)
            right = self.target.tag.root().field_path(right_path)
            if left and right:
                self.scalar(left, right)

    def classic_damage(self):
        """CE keeps author damage settings beside collision; later games use model.

        Only the body vitality and flat shield settings have direct equivalents.
        CE's material ordinals, collision regions and response model are not portable.
        """
        to_classic = self.target.game == "halo1"
        classic = self.target.tag.root() if to_classic else self.source.tag.root()
        modern = self.source.tag.root() if to_classic else self.target.tag.root()
        compact, legacy = self.damage_layouts(modern)
        shield_names = ("maximum shield vitality", "minimum stun damage", "stun time", "recharge time",
                        "shield damaged threshold", "shield damaged effect", "shield depleted effect",
                        "shield recharging effect")
        if legacy is not None and not len(legacy) and not to_classic:
            legacy.add()
        # Reacquire handles after the target block allocation.
        compact, legacy = self.damage_layouts(self.source.tag.root() if to_classic else self.target.tag.root())
        classic = self.target.tag.root() if to_classic else self.source.tag.root()
        body = self.damage_fields(legacy[0], "body") if legacy is not None and len(legacy) else {}
        vitality = body.get("maximum vitality")
        if compact is not None and to_classic and compact.field("maximum vitality").value:
            vitality = compact.field("maximum vitality")
        ce_vitality = classic.field("maximum body vitality")
        if vitality and ce_vitality:
            self.scalar(vitality, ce_vitality) if to_classic else self.scalar(ce_vitality, vitality)
        if compact is not None and not to_classic and ce_vitality:
            self.scalar(ce_vitality, compact.field("maximum vitality"))
        if legacy is not None and len(legacy):
            shield = self.damage_fields(legacy[0], "shield")
            for name in shield_names:
                ce_field = classic.field(name)
                if ce_field and name in shield:
                    self.scalar(shield[name], ce_field) if to_classic else self.scalar(ce_field, shield[name])
        if to_classic:
            for record in ([compact] if compact is not None else []) + (list(legacy) if legacy is not None else []):
                sections = record.field("damage sections")
                if sections and len(sections.as_block()):
                    self.skip("fields without destination equivalent", "CE damage sections/responses", len(sections.as_block()))
        else:
            for name in ("body system shock", "friendly damage resistance", "localized damage effect",
                         "area damage effect threshold", "area damage effect", "body damaged threshold",
                         "body damaged effect", "body depleted effect", "body destroyed threshold",
                         "body destroyed effect", "shield material type", "shield failure function",
                         "shield failure threshold", "failing shield leak fraction"):
                if classic.field(name):
                    self.skip("fields without destination equivalent", "CE collision/" + name)
            if compact is not None:
                self.skip("fields without destination equivalent", "CE shield -> compact named damage sections")
        self.target.tag_has_changes |= bool(self.count)
        return self.count

    def character_physics(self):
        source = self.source.tag.root()
        source_field = source.field("physics")

        def destination():
            return self.target.tag.root().field("physics").as_struct()

        target_field = self.target.tag.root().field("physics")
        if source_field and source_field.type_name == "struct" and target_field and target_field.type_name == "struct":
            self.visit(source_field.as_struct(), destination, "character physics")
            return
        if "halo1" not in {self.source.game, self.target.game}:
            if source_field:
                self.skip("fields without destination equivalent", "character physics")
            return

        # CE stores dimensions and movement tuning flat on the biped, under
        # different labels. Its duplicate object/unit/biped flags are ambiguous.
        aliases = {"height standing": "standing collision height", "height crouching": "crouching collision height",
                   "radius": "collision radius"}
        old = source if self.source.game == "halo1" else self.target.tag.root()
        modern = target_field if self.source.game == "halo1" else source_field
        if not modern or modern.type_name != "struct":
            return
        settings = unique_fields(modern.as_struct())
        for group in CHILDREN["character physics"]:
            field = modern.as_struct().field(group)
            if field and field.type_name == "struct":
                # Keep duplicate flags local; only unique named scalar tuning can
                # be matched to CE's flat layout.
                for name, value in unique_fields(field.as_struct()).items():
                    if name != "flags" and portable_name(name):
                        settings[name] = value if name not in settings else None
        old_fields = unique_fields(old)
        for name, field in settings.items():
            if field is None or name == "flags" or not portable_name(name) or field.type_name in {"struct", "block"}:
                continue
            other = old_fields.get(aliases.get(name, name))
            if other:
                self.scalar(other, field) if self.source.game == "halo1" else self.scalar(field, other)
            elif self.target.game == "halo1":
                self.skip("fields without destination equivalent", "character physics/" + name)

    def vehicle_physics(self):
        left = self.source.tag.root().field("havok vehicle physics")
        right = self.target.tag.root().field("havok vehicle physics")
        if left and right and left.type_name == right.type_name == "struct":
            self.visit(left.as_struct(), lambda: self.target.tag.root().field("havok vehicle physics").as_struct(),
                       "vehicle physics")
        elif left:
            self.skip("fields without destination equivalent", "vehicle physics")
        if self.source.game == "halo2":
            self.halo2_jeep_controls()

    def halo2_jeep_controls(self):
        """Later engines store the Halo 2 jeep's flat controls in a physics-type row."""
        source = self.source.tag.root()
        kind = source.field("type")
        physics = self.target.tag.root().field("physics types")
        if not kind or kind.value != "human jeep" or not physics:
            return
        row = physics.as_struct().field("type-human_jeep")
        if not row or len(row.as_block()):
            return
        row.as_block().add()
        self.count += 1

        def jeep():
            return self.target.tag.root().field_path("physics types/type-human_jeep").as_block()[0]

        for section, names in (
            ("steering control", ("overdampen cusp angle", "overdampen exponent")),
            ("turning control", ("maximum left turn", "maximum right turn (negative)", "turn rate")),
            ("engine", ("engine moment", "engine max angular velocity")),
        ):
            field = jeep().field(section)
            if not field or field.as_struct() is None:
                continue
            for name in names:
                left, right = source.field(name), field.as_struct().field(name)
                if left and right:
                    self.scalar(left, right)
        left, right = source.field("wheel circumference"), jeep().field("wheel circumferance")
        if left and right:
            self.scalar(left, right)
        gears = source.field("gears")
        if gears and jeep().field_path("engine/gears"):
            self.table(gears, lambda: jeep().field_path("engine/gears"), "gears")

    def visit(self, source, get_target, group):
        # Adding rows invalidates native handles throughout the destination file.
        fields = unique_fields(source)
        target_names = {key: field.clean_name for key, field in unique_fields(get_target()).items()}
        for old, new in FIELD_ALIASES.get(group, ()):
            if old in fields and new not in fields and old not in target_names and new in target_names:
                fields[new] = fields.pop(old)
            elif new in fields and old not in fields and new not in target_names and old in target_names:
                fields[old] = fields.pop(new)
        if group == "model_animation_graph":
            for alias in ("resources", "definitions"):
                if alias in fields and alias not in target_names:
                    other = "definitions" if alias == "resources" else "resources"
                    fields[other] = fields[alias]
        for name, left in fields.items():
            if group == "instant responses" and name in {"flags", "flags2"}:
                continue
            if (group == "bitmap" and name in {"fade factor", "blur", "sprite spacing",
                                                "detail fade factor", "blur filter size"}):
                continue
            if name not in target_names:
                if portable_name(name) and (name in SETTINGS.get(group, ())
                        or (group in OBJECTS | BASES | STRUCTS | TABLES | SPECIAL
                            and left.type_name not in {"block", "struct", "data", "array"})):
                    self.skip("fields without destination equivalent", f"{group}/{name}")
                elif name in CHILDREN.get(group, ()) and (left.type_name != "block" or len(left.as_block())):
                    self.skip("fields without destination equivalent", f"{group}/{name}")
                continue
            if not portable_name(name) and name != REQUIRED_REFERENCE.get(group) and not (group == "multiplayer object" and name == "type"):
                continue
            if group in SPECIAL and "!" in left.name:
                # Read-only engine caches sometimes lack a runtime prefix.
                continue

            def destination():
                return get_target().field(target_names[name])

            right = destination()
            if right is None:
                continue
            if left.type_name == right.type_name == "struct":
                object_metadata = group in OBJECTS | BASES | STRUCTS | TABLES and name in BASES | STRUCTS
                graph_definitions = group == "model_animation_graph" and name in {"definitions", "resources"}
                graph_function = group == "functions" and name == "function"
                if object_metadata or graph_definitions or graph_function or name in CHILDREN.get(group, ()):
                    self.visit(left.as_struct(), lambda: destination().as_struct(),
                               "definitions" if name == "resources" else name)
                elif group in OBJECTS | BASES | SPECIAL and name not in EXCLUDED_OBJECT_CONTAINERS:
                    self.skip("unsupported metadata layouts", left.path)
            elif left.type_name == right.type_name == "block":
                if name == "objects" and group != "variants":
                    continue
                if (name in CHILDREN.get(group, ()) or
                        name in TABLES and group in OBJECTS | BASES | STRUCTS | TABLES | {"variants", "polyart_asset", "definitions"}):
                    self.table(left, destination, name)
                elif group in OBJECTS | BASES | SPECIAL and name not in EXCLUDED_OBJECT_CONTAINERS and len(left.as_block()):
                    self.skip("unsupported metadata layouts", left.path)
            elif left.type_name == "data" and group not in CURVES:
                if left.is_function_data() and left.as_data():
                    self.skip("unsupported editor curve mappings", left.path)
                continue
            elif group in OBJECTS | BASES | STRUCTS | TABLES | SPECIAL or name in SETTINGS.get(group, ()):
                try:
                    self.scalar(left, right)
                except (ValueError, TypeError, OverflowError):
                    self.skipped["incompatible values"] += 1

    def default_variant(self):
        original = inherited(self.source.tag.root()).get("default model variant", [])
        fields = inherited(self.target.tag.root())
        target = fields.get("default model variant", [])
        models = fields.get("model", [])
        if not original or not target or not models or not original[0].value or not models[0].value:
            return
        path = Path(models[0].value[1] + ".model")
        if not (self.target.tags_root / path).is_file():
            return
        with read_only_tags(), TagDocument(path, tags_root=self.target.tags_root, game=self.target.game,
                                            must_exist=True) as model:
            if original[0].value in self.index_names(model.tag.root(), "variant"):
                self.scalar(original[0], target[0])

    def apply(self, group):
        if group in {"effect", "particle", "particle_physics", "sound_looping"}:
            from .effect_metadata import EffectMetadata
            EffectMetadata(self).apply(group)
            self.target.tag_has_changes |= bool(self.count)
            return self.count
        if group in AI_TAG_FAMILIES:
            from .ai_metadata import transfer_ai_metadata
            transfer_ai_metadata(self, group)
            self.target.tag_has_changes |= bool(self.count)
            return self.count
        if ((self.source.game == "halo1" and self.source.system_path.suffix == ".model_collision_geometry" and group == "model")
                or (self.target.game == "halo1" and self.source.system_path.suffix == ".model" and group == "collision_model")):
            return self.classic_damage()
        source = self.source.tag.root()
        target = self.target.tag.root
        if group in OBJECTS and "halo1" in {self.source.game, self.target.game}:
            # CE flattens the inheritance tree. Only unambiguous inherited settings can be matched.
            left = inherited(source)
            right = inherited(target())
            direct = unique_fields(source).keys() & unique_fields(target()).keys()
            for key in (left.keys() & right.keys()) - direct:
                if portable_name(key) and key != "flags" and len(left[key]) == len(right[key]) == 1:
                    self.scalar(left[key][0], right[key][0])
        if group == "material":
            # Reach stores sorting on the inherited render method. H4 stores it on the material.
            left = source.descend("render_method") or source
            right = target().descend("render_method") or target()
            if left.field("sort layer") and right.field("sort layer"):
                self.scalar(left.field("sort layer"), right.field("sort layer"))
        self.visit(source, target, group)
        if group in {"biped", "creature"}:
            self.character_physics()
        elif group == "vehicle":
            self.vehicle_physics()
        if group == "weapon":
            self.weapon_tables()
        if group == "bitmap":
            self.bitmap_processing()
        if group == "model":
            self.variants()
            self.damage_settings()
            self.model_tables()
            self.model_material_settings()
        elif group in OBJECTS and self.target.game != "halo1":
            self.default_variant()
        self.target.tag_has_changes |= bool(self.count)
        return self.count
